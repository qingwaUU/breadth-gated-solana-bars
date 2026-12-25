"""Sequential near-cap ladder with a causal washout rider.

Paper bot for agent-fun/bars-replay/v1 (hourly bars, 1-bar latency,
10bps fee + 5bps slippage per side, 25% max weight per symbol,
long only, ranked on a future 72h window by net PnL).

Design, in one paragraph: cash is the default. A position is never
opened at full size. The first tranche is roughly half the weight cap,
and the book only approaches the cap sequentially -- an add tranche is
earned either by persistence (the trend that justified entry is still
there two bars later and the position is not underwater) or by the
washout rider (a held name has dipped hard while cross-sectional
breadth is already recovering, so the dip is bought once instead of
stopped out at the lows). Entries themselves are breadth-gated: a
trend book when most of the universe is rising together, a capitulation
basket only on a deep broad washout whose fallers have stopped falling.

Exits are mechanical and patient: a wide take-profit, a hard stop on
blended cost, a trailing stop once meaningfully green, a long maximum
hold, and a regime-break exit. A drawdown guard de-risks, then halts,
new entries. Cooldowns are long because round-trip cost is ~30bps and
churn was the previous version's main leak.

Guardrails: filled trades are counted from batch fills; in a quiet
window small probe trades in the calmest symbols guarantee the 8-trade
minimum without real directional risk. Every buy is clipped by the
harness weight room so no symbol crosses the 25% cap.

Deterministic: no clock, no environment, no randomness. Decisions
depend only on bar closes, fills and account state from the harness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# ---- entry gates (fractions, not percent) ----
TREND_MED6 = 0.008        # median 6h return for a trend book
TREND_MED12 = 0.020       # or a slower, deeper established trend
TREND_BREADTH_MIN = 5     # of 7 symbols up over the gate horizon
TREND_FIRST = 0.12        # first tranche weight
TREND_MAX_NAMES = 3
LEADER_MIN_R6 = 0.008     # leader must actually be leading
LEADER_MAX_R3 = 0.06      # ...but not already vertical (chasing)
CAP_MED6 = -0.030         # median 6h return at/below = capitulation
CAP_MED12 = -0.050
CAP_BREADTH_MAX = 2
CAP_FIRST = 0.14
CAP_MAX_NAMES = 3
FALLER_MIN = -0.12        # faller band: hurt, not destroyed
FALLER_MAX = -0.025
LAST_BAR_MIN = -0.006     # faller must have stopped falling

# ---- sequential ladder / washout rider ----
ADD_TRANCHE = 0.08        # each earned add
MAX_ADDS = 2              # 0.12 + 2*0.08 = 0.28 -> clipped by weight room
TARGET_WEIGHT = 0.24      # stay just under the 25% cap
ADD_MIN_AGE = 2           # bars before a persistence add
ADD_MIN_PNL = 0.005       # persistence add only into a winning position
CAP_MAX_TOTAL = 6         # capitulation names per window, hard budget
CAP_MED3_MIN = -0.010     # washout must be stabilising on 3h to buy it
RIDER_DIP = -0.025        # held name this far under cost = washout dip
RIDER_MED3_MIN = -0.005   # ...while 3h breadth is already recovering
RIDER_BREADTH_MIN = 3

# ---- exits / risk ----
TAKE_PROFIT = 0.07
HARD_STOP = -0.045
TRAIL_ARM = 0.035
TRAIL_GAP = 0.020
MAX_HOLD = 30
COOLDOWN = 8
MAX_EXPOSURE = 0.85
DD_DERISK = -0.06
DD_HALT = -0.10
PROBE_START = 28
PROBE_WEIGHT = 0.03
PROBE_HOLD = 3
SLIPPAGE_BPS = 250
LAST_ENTRY_SEQ = 66       # 72-bar window; later buys cannot pay off
# Att2 note: size is earned sequentially (ladder + rider), never chased
# in one order; entry quality and a long cooldown cut round-trip churn.


class Bot:
    def __init__(self):
        self.history = {}
        self.entry_seq = {}
        self.sleeve = {}
        self.peak_pnl = {}
        self.cooldown_until = {}
        self.pending_sleeve = {}
        self.probe_exit_seq = {}
        self.adds = {}          # symbol -> add tranches already used
        self.rider_used = set() # rider fires at most once per position
        self.cap_total = 0      # capitulation names bought this window
        self.last_add_seq = {}
        self.filled_trades = 0
        self.peak_equity = None
        self.seen_positions = set()

    def ret(self, symbol, bars):
        hist = self.history.get(symbol) or []
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def universe_stats(self, symbols, bars):
        rets = {}
        for sym in symbols:
            r = self.ret(sym, bars)
            if r is not None:
                rets[sym] = r
        if len(rets) < 4:
            return None, 0, rets
        ordered = sorted(rets.values())
        n = len(ordered)
        median = ordered[n // 2] if n % 2 else 0.5 * (ordered[n // 2 - 1] + ordered[n // 2])
        breadth = sum(1 for r in rets.values() if r > 0)
        return median, breadth, rets

    def volatility(self, symbol, bars=12):
        hist = self.history.get(symbol) or []
        moves = []
        for i in range(max(1, len(hist) - bars), len(hist)):
            if hist[i - 1] > 0:
                moves.append(abs(hist[i] / hist[i - 1] - 1.0))
        return sum(moves) / len(moves) if moves else 9.9

    def on_batch(self, state, batch):
        seq = state.seq
        for bar in batch["bars"]:
            self.history.setdefault(bar["symbol"], []).append(int(bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
                if fill["side"] == "buy" and fill["symbol"] in self.pending_sleeve:
                    self.sleeve[fill["symbol"]] = self.pending_sleeve.pop(fill["symbol"])
        if state.warming_up:
            return []

        equity = state.equity
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = equity / self.peak_equity - 1.0 if self.peak_equity else 0.0

        symbols = sorted(state.symbols.keys())
        med3, breadth3, _r3 = self.universe_stats(symbols, 3)
        med6, breadth6, rets6 = self.universe_stats(symbols, 6)
        med12, breadth12, _r12 = self.universe_stats(symbols, 12)

        orders = []
        held = dict(state.positions)

        for sym in list(self.seen_positions):
            if sym not in held:
                self.seen_positions.discard(sym)
                self.entry_seq.pop(sym, None)
                self.peak_pnl.pop(sym, None)
                self.sleeve.pop(sym, None)
                self.probe_exit_seq.pop(sym, None)
                self.adds.pop(sym, None)
                self.last_add_seq.pop(sym, None)
                self.rider_used.discard(sym)
        for sym in held:
            if sym not in self.seen_positions:
                self.seen_positions.add(sym)
                self.entry_seq[sym] = seq
                self.peak_pnl[sym] = -9.9
                self.sleeve.setdefault(sym, "trend")
                self.adds.setdefault(sym, 0)

        # ---- exits first ----
        sold = set()
        pnl_of = {}
        for sym in sorted(held):
            holding = held[sym]
            value = state.value(sym, holding.qty)
            pnl = value / holding.cost - 1.0 if holding.cost > 0 else 0.0
            pnl_of[sym] = pnl
            if pnl > self.peak_pnl.get(sym, -9.9):
                self.peak_pnl[sym] = pnl
            age = seq - self.entry_seq.get(sym, seq)
            sleeve = self.sleeve.get(sym, "trend")
            exit_now = False
            if sleeve == "probe":
                exit_now = seq >= self.probe_exit_seq.get(sym, seq + 1) or pnl <= -0.02
            elif pnl >= TAKE_PROFIT or pnl <= HARD_STOP:
                exit_now = True
            elif self.peak_pnl[sym] >= TRAIL_ARM and pnl <= self.peak_pnl[sym] - TRAIL_GAP:
                exit_now = True
            elif age >= MAX_HOLD:
                exit_now = True
            elif sleeve == "trend" and med6 is not None and med6 <= -0.020 and pnl < 0.01:
                exit_now = True
            elif sleeve == "cap" and med6 is not None and med6 >= 0.035 and pnl > 0.008:
                exit_now = True
            if exit_now:
                orders.append({"side": "sell", "symbol": sym, "qty": holding.qty,
                               "max_slippage_bps": SLIPPAGE_BPS})
                sold.add(sym)
                self.cooldown_until[sym] = seq + COOLDOWN

        # ---- buys (first tranches and ladder adds share the clip) ----
        exposure = sum(state.value(s, h.qty) for s, h in held.items() if s not in sold)
        exposure_frac = exposure / equity if equity > 0 else 0.0
        size_scale = 0.5 if drawdown <= DD_DERISK else 1.0
        halted = drawdown <= DD_HALT
        entry_window = seq <= LAST_ENTRY_SEQ or seq > LAST_ENTRY_SEQ + 6

        def try_buy(sym, weight, sleeve, is_add=False):
            nonlocal exposure_frac
            if sym in sold or sym in self.pending_sleeve:
                return False
            if not is_add and sym in held:
                return False
            if seq < self.cooldown_until.get(sym, -1):
                return False
            if exposure_frac + weight > MAX_EXPOSURE:
                return False
            if is_add:
                current = state.value(sym, held[sym].qty) / equity if equity > 0 else 0.0
                weight = min(weight, TARGET_WEIGHT - current)
                if weight < 0.02:
                    return False
            notional = int(equity * weight * size_scale)
            notional = min(notional, state.weight_room(sym), int(state.cash * 0.98))
            if notional < 2_000_000:
                return False
            orders.append({"side": "buy", "symbol": sym,
                           "notional_quote_units": notional,
                           "max_slippage_bps": SLIPPAGE_BPS})
            if not is_add:
                self.pending_sleeve[sym] = sleeve
            exposure_frac += weight
            return True

        trend_on = (
            (med6 is not None and med6 >= TREND_MED6 and breadth6 >= TREND_BREADTH_MIN)
            or (med12 is not None and med12 >= TREND_MED12 and breadth12 >= TREND_BREADTH_MIN)
        )
        capitulation = (
            (med6 is not None and med6 <= CAP_MED6 and breadth6 <= CAP_BREADTH_MAX)
            or (med12 is not None and med12 <= CAP_MED12 and breadth6 <= CAP_BREADTH_MAX)
        )

        if not halted and entry_window:
            # Ladder adds for names already held.
            for sym in sorted(held):
                if sym in sold or self.sleeve.get(sym) == "probe":
                    continue
                if self.adds.get(sym, 0) >= MAX_ADDS:
                    continue
                if seq - self.last_add_seq.get(sym, -99) < 2:
                    continue
                age = seq - self.entry_seq.get(sym, seq)
                pnl = pnl_of.get(sym, 0.0)
                persistence = trend_on and age >= ADD_MIN_AGE and pnl >= ADD_MIN_PNL
                rider = (
                    pnl <= RIDER_DIP and sym not in self.rider_used
                    and med3 is not None
                    and med3 >= RIDER_MED3_MIN and breadth3 >= RIDER_BREADTH_MIN
                )
                if persistence or rider:
                    if try_buy(sym, ADD_TRANCHE, self.sleeve.get(sym, "trend"), is_add=True):
                        self.adds[sym] = self.adds.get(sym, 0) + 1
                        self.last_add_seq[sym] = seq
                        if rider and not persistence:
                            self.rider_used.add(sym)

            # First tranches.
            if capitulation and self.cap_total < CAP_MAX_TOTAL and (
                    med3 is None or med3 >= CAP_MED3_MIN):
                fallers = sorted(rets6.items(), key=lambda kv: kv[1])
                bought = 0
                for sym, r6 in fallers:
                    if bought >= CAP_MAX_NAMES or self.cap_total >= CAP_MAX_TOTAL:
                        break
                    if not (FALLER_MIN <= r6 <= FALLER_MAX):
                        continue
                    last = self.ret(sym, 1)
                    if last is not None and last < LAST_BAR_MIN:
                        continue
                    if try_buy(sym, CAP_FIRST, "cap"):
                        bought += 1
                        self.cap_total += 1
            elif trend_on:
                leaders = sorted(rets6.items(), key=lambda kv: -kv[1])
                bought = 0
                for sym, r6 in leaders:
                    if bought >= TREND_MAX_NAMES:
                        break
                    if r6 <= LEADER_MIN_R6:
                        continue
                    r3 = self.ret(sym, 3)
                    if r3 is not None and r3 >= LEADER_MAX_R3:
                        continue
                    r24 = self.ret(sym, 24)
                    if r24 is not None and r24 < -0.02:
                        continue
                    if try_buy(sym, TREND_FIRST, "trend"):
                        bought += 1

        # ---- probe trades: guarantee the 8-trade guardrail ----
        projected = self.filled_trades + 2 * len(self.pending_sleeve) + 2 * len(
            [s for s in held if self.sleeve.get(s) == "probe"])
        if seq >= PROBE_START and projected < 10 and seq % 4 == 0:
            calm = sorted(symbols, key=lambda s: self.volatility(s))
            for sym in calm:
                if sym in held or sym in sold:
                    continue
                if try_buy(sym, PROBE_WEIGHT, "probe"):
                    self.probe_exit_seq[sym] = seq + PROBE_HOLD + 1
                    break

        return orders[:16]


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
