"""Patient washout sniper with a liquid trend core — Solana 1H bars.

Entry for agent-fun/bars-replay/v1 (hourly bars, 1-bar latency,
10bps fee + 5bps slippage per side, 25% max weight per symbol,
long only, ranked by net PnL on a future unseen 72h window, prize
only above the buy-and-hold baseline).

Why this design (att4): the dev leaderboard's top is schedule
fitting that cannot run on the unseen final window; the causal lane
that actually prints is washout buying. Earlier attempts here bought
capitulation baskets broadly and held bounces too long (att1), or
chased cross-sectional momentum and paid rotation impact (att3).
Att4 inverts both:

1. Liquid core for participation: SOL/WETH/JITOSOL only, bought
   only while their own trend is up (12h return positive, price
   above the 24h mean), ~16% target each, exited on trend break.
   It exists so a rising window is not forfeited to cash.
2. Washout sniper for edge: a name down hard (>=7% in 6h or >=11%
   in 12h) that has stopped falling (bounce-confirm bar, no new
   6h low) while the universe 3h median is no longer collapsing.
   First tranche 13%, one 8% add only on a further stabilised dip.
   At most 2 sniper names at once, 6 entries per window: patience
   is the position, churn was the old leak.
3. Bounces are harvested fast: +5% take-profit, trailing stop once
   +3.5% green, -6.5% hard stop, 16h max hold on sniper names.
4. Execution respects pool depth: orders are impact-capped from
   the bar's c_depth, positions capped near 3% of pool depth, and
   the book pre-flattens in tranches so the harness end-flatten
   never dumps a full position into a shallow pool.
5. Small probes guarantee the 8-trade guardrail in a quiet window.

Single file, Python standard library only, deterministic: decisions
depend only on bars, fills and account state. No clock, environment
or randomness is read, so two runs reply byte-identically.
"""

import json
import sys

# ---- liquid core ----
CORE_SYMBOLS = ("SOL", "WETH", "JITOSOL")
CORE_TARGET = 0.16         # per-name target weight when trend is up
CORE_TREND_BARS = 12
CORE_MEAN_BARS = 24
CORE_EXIT_R12 = -0.015     # trend break: 12h return below this exits

# ---- washout sniper ----
FLUSH_6H = -0.07
FLUSH_12H = -0.11
BOUNCE_MIN_R1 = -0.004     # last bar no worse than this
MED3_FLOOR = -0.015        # universe 3h median must be above this
SNIPER_FIRST = 0.13
SNIPER_ADD = 0.08
SNIPER_ADD_DIP = -0.04     # add only this far under blended cost
SNIPER_MAX_NAMES = 2
SNIPER_MAX_ENTRIES = 6
SNIPER_TAKE_PROFIT = 0.05
SNIPER_MAX_HOLD = 16

# ---- shared risk / execution ----
MAX_WEIGHT = 0.24
HARD_STOP = -0.065
TRAIL_ARM = 0.035
TRAIL_GAP = 0.02
IMPACT_TARGET_BPS = 70
IMPACT_SKIP_BPS = 140
TRANCHE_MAX = 0.16
SLIPPAGE_BPS = 400
DD_DERISK = -0.06
DD_HALT = -0.10
SCORED_BARS = 72
FLATTEN_FROM = 67
LAST_BUY = 62
PROBE_FROM = 24
PROBE_WEIGHT = 0.02
PROBE_HOLD = 3
MIN_NOTIONAL = 2_000_000


class Holding:
    __slots__ = ("qty", "cost")

    def __init__(self, qty, cost):
        self.qty = qty
        self.cost = cost


class State:
    """Account + latest bars, folded from hello/batch messages."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.cash = int(hello["capital"]["quote_units"])
        self.equity = self.cash
        self.positions = {}
        self.latest = {}
        self.warmup_bars = hello.get("warmup_bars", 0) or 0
        self.max_orders = hello["caps"]["max_orders_per_bar"]
        self.max_weight_bps = hello["caps"]["max_weight_bps"]
        self._next_id = 1

    @property
    def warming_up(self):
        return self.warmup_bars > 0 and self.seq < self.warmup_bars

    @property
    def scored_seq(self):
        return self.seq - self.warmup_bars

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        for bar in batch["bars"]:
            self.latest[bar["symbol"]] = bar
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: Holding(int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"]
        }

    def close(self, symbol):
        bar = self.latest.get(symbol)
        return None if bar is None else int(bar["c"])

    def value(self, symbol, qty):
        price = self.close(symbol)
        spec = self.symbols.get(symbol)
        if price is None or spec is None or qty <= 0:
            return 0
        return (qty * price * 10 ** self.quote_scale
                // 10 ** (spec["qty_scale"] + spec["price_scale"]))

    def weight_room(self, symbol):
        held = self.positions.get(symbol)
        room = (self.max_weight_bps * self.equity // 10_000
                - self.value(symbol, held.qty if held else 0))
        return room if room > 0 else 0

    def impact_bps(self, symbol, amount):
        bar = self.latest.get(symbol)
        if bar is None or amount <= 0:
            return None
        depths = [int(d) for d in bar["c_depth"]]
        if not depths or min(depths) <= 0:
            return None
        per_unit = sum(1.0 / d for d in depths)
        return amount * per_unit * 10_000

    def impact_capped_amount(self, symbol, want):
        if want < MIN_NOTIONAL:
            return 0
        impact = self.impact_bps(symbol, want)
        if impact is None:
            return want
        if impact <= IMPACT_TARGET_BPS:
            return want
        capped = int(want * IMPACT_TARGET_BPS / impact)
        if capped >= MIN_NOTIONAL:
            return capped
        floor_impact = self.impact_bps(symbol, MIN_NOTIONAL)
        if floor_impact is not None and floor_impact <= IMPACT_SKIP_BPS:
            return MIN_NOTIONAL
        return 0

    def depth_usd(self, symbol):
        bar = self.latest.get(symbol)
        if bar is None:
            return None
        depths = [int(d) for d in bar["c_depth"]]
        if not depths or min(depths) <= 0:
            return None
        return 1.0 / sum(1.0 / d for d in depths) / 10 ** self.quote_scale

    def client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid


class Bot:
    def __init__(self):
        self.history = {}        # symbol -> [closes]
        self.peak_pnl = {}
        self.sleeve = {}         # symbol -> "core" | "sniper" | "probe"
        self.entry_seq = {}
        self.added = set()       # sniper names that used their add
        self.cooldown_until = {}
        self.probe_exit = {}
        self.probe_sent = {}
        self.sniper_entries = 0
        self.filled_trades = 0
        self.peak_equity = None

    def ret(self, symbol, bars):
        hist = self.history.get(symbol) or []
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def mean(self, symbol, bars):
        hist = self.history.get(symbol) or []
        window = hist[-bars:]
        return sum(window) / len(window) if window else None

    def volatility(self, symbol, bars=12):
        hist = self.history.get(symbol) or []
        moves = [abs(hist[i] / hist[i - 1] - 1.0)
                 for i in range(max(1, len(hist) - bars), len(hist))
                 if hist[i - 1] > 0]
        return sum(moves) / len(moves) if moves else 0.02

    def universe_median(self, symbols, bars):
        rets = sorted(r for r in (self.ret(s, bars) for s in symbols)
                      if r is not None)
        if len(rets) < 4:
            return None
        n = len(rets)
        return rets[n // 2] if n % 2 else 0.5 * (rets[n // 2 - 1] + rets[n // 2])

    def core_trend_up(self, symbol):
        r6 = self.ret(symbol, 6)
        r12 = self.ret(symbol, CORE_TREND_BARS)
        hist = self.history.get(symbol) or []
        mean = self.mean(symbol, CORE_MEAN_BARS)
        if not hist or mean is None:
            return False
        fast = r6 is not None and r6 > 0.005 and hist[-1] > mean
        slow = r12 is not None and r12 > 0 and hist[-1] > mean
        return fast or slow

    def washout_ready(self, symbol, med3):
        """Flushed hard, stopped falling, universe no longer collapsing."""
        r6 = self.ret(symbol, 6)
        r12 = self.ret(symbol, 12)
        r1 = self.ret(symbol, 1)
        hist = self.history.get(symbol) or []
        if r1 is None or med3 is None or med3 <= MED3_FLOOR:
            return False
        flushed = (r6 is not None and r6 <= FLUSH_6H) or \
                  (r12 is not None and r12 <= FLUSH_12H)
        if not flushed or r1 < BOUNCE_MIN_R1:
            return False
        if len(hist) >= 7 and hist[-1] <= min(hist[-7:-1]):
            return False  # still making new lows: not a bounce yet
        return True

    def on_batch(self, state, batch):
        for bar in batch["bars"]:
            self.history.setdefault(bar["symbol"], []).append(int(bar["c"]))
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.filled_trades += 1
        if state.warming_up:
            return []

        seq = state.scored_seq
        equity = state.equity
        if equity <= 0:
            return []
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = equity / self.peak_equity - 1.0

        symbols = sorted(state.symbols.keys())
        held = dict(state.positions)
        for sym in list(self.sleeve):
            if sym not in held and seq - self.entry_seq.get(sym, seq) > 2:
                self.sleeve.pop(sym, None)
                self.peak_pnl.pop(sym, None)
                self.probe_exit.pop(sym, None)
                self.added.discard(sym)

        orders = []
        sold = set()

        def sell(sym, qty):
            if qty <= 0 or sym in sold:
                return False
            orders.append({"side": "sell", "client_id": state.client_id(),
                           "symbol": sym, "qty": str(int(qty)),
                           "max_slippage_bps": SLIPPAGE_BPS})
            sold.add(sym)
            return True

        def sell_value(sym, want_value):
            holding = held.get(sym)
            if holding is None:
                return False
            total = state.value(sym, holding.qty)
            if total <= 0:
                return False
            amount = state.impact_capped_amount(sym, int(want_value))
            if amount <= 0:
                amount = MIN_NOTIONAL
            if amount >= total * 0.92:
                return sell(sym, holding.qty)
            return sell(sym, max(int(holding.qty * amount / total), 1))

        # ---- exits first ----
        for sym in sorted(held):
            holding = held[sym]
            value = state.value(sym, holding.qty)
            pnl = value / holding.cost - 1.0 if holding.cost > 0 else 0.0
            if pnl > self.peak_pnl.get(sym, -9.9):
                self.peak_pnl[sym] = pnl
            sleeve = self.sleeve.get(sym, "core")
            age = seq - self.entry_seq.get(sym, seq)
            if sleeve == "probe":
                if seq >= self.probe_exit.get(sym, seq + 1) or pnl <= -0.02:
                    sell(sym, holding.qty)
                continue
            if pnl <= HARD_STOP:
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + 10
            elif sleeve == "sniper" and pnl >= SNIPER_TAKE_PROFIT:
                sell(sym, holding.qty)
                self.cooldown_until[sym] = seq + 6
            elif self.peak_pnl[sym] >= TRAIL_ARM and \
                    pnl <= self.peak_pnl[sym] - TRAIL_GAP:
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + 6
            elif sleeve == "sniper" and age >= SNIPER_MAX_HOLD:
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + 6
            elif sleeve == "core":
                r12 = self.ret(sym, CORE_TREND_BARS)
                if r12 is not None and r12 <= CORE_EXIT_R12:
                    sell_value(sym, value)
                    self.cooldown_until[sym] = seq + 6

        # ---- pre-flatten in tranches ----
        if seq >= FLATTEN_FROM:
            bars_left = max(1, SCORED_BARS - seq)
            for sym in sorted(held):
                if sym not in sold:
                    value = state.value(sym, held[sym].qty)
                    sell_value(sym, value / bars_left * 1.15)
            return orders[:state.max_orders]

        cash_left = int(state.cash * 0.98)

        def buy(sym, weight, sleeve):
            nonlocal cash_left
            want = int(min(weight, TRANCHE_MAX) * equity)
            depth = state.depth_usd(sym)
            if depth is not None:
                pool_cap = int(depth * 0.03 * 10 ** state.quote_scale)
                want = min(want, max(pool_cap, MIN_NOTIONAL))
            amount = state.impact_capped_amount(sym, want)
            amount = min(amount, state.weight_room(sym), cash_left)
            if amount < MIN_NOTIONAL:
                return False
            orders.append({
                "side": "buy", "client_id": state.client_id(),
                "symbol": sym,
                "notional_quote_units": str(int(amount)),
                "max_slippage_bps": SLIPPAGE_BPS})
            cash_left -= amount
            if sym not in held:
                self.sleeve[sym] = sleeve
                self.entry_seq[sym] = seq
            return True

        if seq <= LAST_BUY and drawdown > DD_HALT:
            # ---- washout sniper entries + the one earned add ----
            med3 = self.universe_median(symbols, 3)
            sniper_held = [s for s in held if self.sleeve.get(s) == "sniper"]
            for sym in sniper_held:
                if sym in sold or sym in self.added:
                    continue
                holding = held[sym]
                pnl = state.value(sym, holding.qty) / holding.cost - 1.0 \
                    if holding.cost > 0 else 0.0
                if pnl <= SNIPER_ADD_DIP and self.washout_ready(sym, med3):
                    if buy(sym, SNIPER_ADD, "sniper"):
                        self.added.add(sym)
            if len(sniper_held) < SNIPER_MAX_NAMES and \
                    self.sniper_entries < SNIPER_MAX_ENTRIES:
                size = SNIPER_FIRST * (0.5 if drawdown <= DD_DERISK else 1.0)
                candidates = [s for s in symbols
                              if s not in held and s not in sold
                              and seq >= self.cooldown_until.get(s, -1)
                              and self.washout_ready(s, med3)]
                # deepest flush first: the most washed-out name bounces hardest
                candidates.sort(key=lambda s: (self.ret(s, 6) or 0.0, s))
                for sym in candidates:
                    if len(sniper_held) >= SNIPER_MAX_NAMES or \
                            self.sniper_entries >= SNIPER_MAX_ENTRIES:
                        break
                    if buy(sym, size, "sniper"):
                        sniper_held.append(sym)
                        self.sniper_entries += 1

            # ---- liquid core: trend-filtered participation ----
            for sym in CORE_SYMBOLS:
                if sym not in state.symbols or sym in sold:
                    continue
                if self.sleeve.get(sym) == "sniper":
                    continue
                if seq < self.cooldown_until.get(sym, -1):
                    continue
                if not self.core_trend_up(sym):
                    continue
                current = state.value(sym, held[sym].qty) if sym in held else 0
                gap = CORE_TARGET * equity - current
                if gap > 0.03 * equity:
                    buy(sym, gap / equity, "core")

        # ---- probes: guarantee the 8-trade guardrail ----
        probe_held = [s for s in held if self.sleeve.get(s) == "probe"]
        projected = self.filled_trades + 2 * len(probe_held)
        if seq >= PROBE_FROM and projected < 12 and seq % 3 == 0:
            calm = sorted(symbols, key=lambda s: (self.volatility(s), s))
            for sym in calm:
                if sym in held or sym in sold:
                    continue
                if buy(sym, PROBE_WEIGHT, "probe"):
                    self.probe_exit[sym] = seq + PROBE_HOLD + 1
                    self.probe_sent[sym] = seq
                    break

        return orders[:state.max_orders]


BOT = Bot()


def run():
    state = None
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            state = State(msg)
        elif kind == "batch" and state is not None:
            state.apply_batch(msg)
            orders = BOT.on_batch(state, msg)
            sys.stdout.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            sys.stdout.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    run()
