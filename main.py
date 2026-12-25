"""Breadth-seat washout auction — Solana 1H bars (att5).

Entry for agent-fun/bars-replay/v1 (hourly bars, 1-bar latency,
10bps fee + 5bps slippage per side, 25% max weight per symbol),
ranked by net PnL on a future unseen 72h window.

One lane only, no trend core: cash is the default and capital
enters only through washout seats. Seats open when the flush is
systemic (>=40% of the universe down over 24h) or a single name
is extreme. Candidates flushed over 24h/72h horizons that have
stopped falling compete in a volatility-normalised auction for up
to four seats; each seat is built toward the weight cap in staged
top-ups that never chase price above entry. Exits use a decaying
take-profit hurdle (7% -> 5% -> 3% with age), a +4% trailing lock,
a -6% hard stop and a 24-36h time exit.

Deterministic, Python standard library only. Decisions depend only
on bars, fills and account state; no clock, environment or
randomness is read.
"""

import json
import math
import sys

SCORED_BARS = 72
FLATTEN_FROM = 67
LAST_BUY = 60
MIN_NOTIONAL = 2_000_000          # $2 in micro quote units
SLIPPAGE_BPS = 400
IMPACT_TARGET_BPS = 70
IMPACT_SKIP_BPS = 140
TRANCHE_MAX = 0.13                # largest single order, fraction of equity
DEPTH_CAP_FRAC = 0.03             # position cap vs pool depth

BREADTH_MIN = 0.40                # share of universe down 24h to open seats
EXTREME_24H = -0.10               # solo-seat flush, no breadth needed
FLUSH_24H = -0.05
FLUSH_72H = -0.09
FLUSH_12H = -0.065                # fallback when history is short
STABLE_R1 = -0.003                # last bar no worse than -0.3%
SEAT_MAX = 4
SEAT_CAP = 0.24
SEAT_FIRST = 0.12
SEAT_TOPUP = 0.06
TOPUP_AGES = (2, 5)               # hours after entry a top-up may fire
TOPUP_MAX_PREMIUM = 0.01          # never top up above entry +1%
MAX_SEATS_WINDOW = 8
COOLDOWN = 8

HARD_STOP = -0.06
TRAIL_ARM = 0.04
TRAIL_GIVEBACK = 0.0125
TIME_EXIT = 24
TIME_EXIT_HARD = 36
DD_HALVE = -0.05
DD_HALT = -0.09

PROBE_FROM = 44
PROBE_WEIGHT = 0.02
PROBE_HOLD = 3
TRADE_FLOOR = 8


def take_profit(age):
    """Decaying hurdle: the longer a bounce takes, the less we ask."""
    if age <= 6:
        return 0.07
    if age <= 14:
        return 0.05
    return 0.03


class Holding:
    __slots__ = ("qty", "cost")

    def __init__(self, qty, cost):
        self.qty = qty
        self.cost = cost


class State:
    """Account + latest bars, folded from hello/batch messages."""

    def __init__(self, hello):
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
        return amount * sum(1.0 / d for d in depths) * 10_000

    def impact_capped_amount(self, symbol, want):
        if want < MIN_NOTIONAL:
            return 0
        impact = self.impact_bps(symbol, want)
        if impact is None or impact <= IMPACT_TARGET_BPS:
            return want
        capped = int(want * IMPACT_TARGET_BPS / impact)
        if capped >= MIN_NOTIONAL:
            return capped
        floor = self.impact_bps(symbol, MIN_NOTIONAL)
        if floor is not None and floor <= IMPACT_SKIP_BPS:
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
        self.history = {}          # symbol -> [closes]
        self.seat_entry = {}       # symbol -> scored seq of seat entry
        self.seat_entry_px = {}    # symbol -> close at entry
        self.topups_done = {}      # symbol -> count
        self.peak_pnl = {}
        self.probe_exit = {}
        self.cooldown_until = {}
        self.seats_opened = 0
        self.filled_trades = 0
        self.peak_equity = None

    # ---- series helpers -------------------------------------------------
    def ret(self, symbol, bars):
        hist = self.history.get(symbol) or []
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def volatility(self, symbol, bars=24):
        hist = self.history.get(symbol) or []
        rets = [math.log(hist[i] / hist[i - 1])
                for i in range(max(1, len(hist) - bars), len(hist))
                if hist[i - 1] > 0 and hist[i] > 0]
        if len(rets) < 4:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var) or None

    def stabilised(self, symbol):
        r1 = self.ret(symbol, 1)
        hist = self.history.get(symbol) or []
        if r1 is None or r1 < STABLE_R1:
            return False
        if len(hist) >= 13 and hist[-1] <= min(hist[-13:-1]):
            return False           # still printing new 12h lows
        return True

    def median_ret(self, symbols, bars):
        rets = sorted(r for r in (self.ret(s, bars) for s in symbols)
                      if r is not None)
        if not rets:
            return None
        mid = len(rets) // 2
        return rets[mid] if len(rets) % 2 else (rets[mid - 1] + rets[mid]) / 2

    def flush_depth(self, symbol, pullback=False):
        """Deepest qualifying flush, or None if the name has not flushed.

        In a confirmed uptrend (universe median +72h) a -3%/24h
        pullback counts: participation comes through the same seat
        lane, not a separate trend core.
        """
        r24, r72, r12 = (self.ret(symbol, 24), self.ret(symbol, 72),
                         self.ret(symbol, 12))
        depths = []
        if r24 is not None and r24 <= (-0.03 if pullback else FLUSH_24H):
            depths.append(-r24)
        if r72 is not None and r72 <= FLUSH_72H:
            depths.append(-r72 * 0.8)
        if not depths and r24 is None and r12 is not None \
                and r12 <= FLUSH_12H:
            depths.append(-r12)
        return max(depths) if depths else None

    # ---- main -----------------------------------------------------------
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
        for sym in list(self.seat_entry):
            if sym not in held and seq - self.seat_entry[sym] > 2:
                self.seat_entry.pop(sym, None)
                self.seat_entry_px.pop(sym, None)
                self.topups_done.pop(sym, None)
                self.peak_pnl.pop(sym, None)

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
            if want_value >= total * 0.97:
                return sell(sym, holding.qty)
            qty = int(holding.qty * want_value / total)
            return sell(sym, qty) if qty > 0 else False

        # ---- exits ------------------------------------------------------
        for sym in sorted(held):
            holding = held[sym]
            value = state.value(sym, holding.qty)
            if value <= 0 or holding.cost <= 0:
                continue
            pnl = value / holding.cost - 1.0
            self.peak_pnl[sym] = max(self.peak_pnl.get(sym, pnl), pnl)
            age = seq - self.seat_entry.get(sym, seq)
            if sym in self.probe_exit:
                if seq >= self.probe_exit[sym]:
                    sell(sym, holding.qty)
                    self.probe_exit.pop(sym, None)
                continue
            if pnl <= HARD_STOP:
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + COOLDOWN
            elif pnl >= take_profit(age):
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + COOLDOWN
            elif self.peak_pnl[sym] >= TRAIL_ARM and \
                    pnl <= self.peak_pnl[sym] - TRAIL_GIVEBACK:
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + COOLDOWN
            elif age >= TIME_EXIT_HARD or (age >= TIME_EXIT and pnl > -0.01):
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + COOLDOWN

        # ---- pre-flatten --------------------------------------------------
        if seq >= FLATTEN_FROM:
            bars_left = max(1, SCORED_BARS - seq)
            for sym in sorted(held):
                if sym in sold:
                    continue
                value = state.value(sym, held[sym].qty)
                if value > 0:
                    sell_value(sym, value / bars_left * 1.15)
            return orders[:state.max_orders]

        if seq > LAST_BUY or drawdown <= DD_HALT:
            return orders[:state.max_orders]

        cash_left = int(state.cash * 0.98)

        def buy(sym, weight):
            nonlocal cash_left
            want = int(min(weight, TRANCHE_MAX) * equity)
            depth = state.depth_usd(sym)
            if depth:
                held_value = state.value(
                    sym, held[sym].qty) if sym in held else 0
                cap = int(DEPTH_CAP_FRAC * depth
                          * 10 ** state.quote_scale) - held_value
                want = min(want, cap)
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
            return True

        size_scale = 0.5 if drawdown <= DD_HALVE else 1.0
        med3 = self.median_ret(symbols, 3)
        collapsing = med3 is not None and med3 <= -0.015
        # Shallow pullback seats were sim-tested and hurt chop/flush
        # regimes, so seats require a real flush in every regime.
        pullback_regime = False

        # ---- seat top-ups: pyramid only while not chasing ---------------
        for sym in sorted(held):
            if sym in sold or sym not in self.seat_entry \
                    or sym in self.probe_exit:
                continue
            age = seq - self.seat_entry[sym]
            done = self.topups_done.get(sym, 0)
            if done >= len(TOPUP_AGES) or age < TOPUP_AGES[done]:
                continue
            entry_px = self.seat_entry_px.get(sym)
            close = state.close(sym)
            value = state.value(sym, held[sym].qty)
            if not entry_px or not close:
                continue
            if close > entry_px * (1.0 + TOPUP_MAX_PREMIUM):
                continue
            if value >= SEAT_CAP * equity * 0.97:
                continue
            if collapsing or not self.stabilised(sym):
                continue
            if buy(sym, SEAT_TOPUP * size_scale):
                self.topups_done[sym] = done + 1

        # ---- seat auction -------------------------------------------------
        down24 = [s for s in symbols
                  if (self.ret(s, 24) or 0.0) < 0]
        breadth = len(down24) / len(symbols) if symbols else 0.0
        open_seats = sum(1 for s in held if s in self.seat_entry
                         and s not in self.probe_exit)
        if True:
            candidates = []
            for sym in symbols:
                if sym in held or sym in sold:
                    continue
                if seq < self.cooldown_until.get(sym, -1):
                    continue
                if collapsing:
                    continue
                depth_flush = self.flush_depth(sym, pullback_regime)
                if depth_flush is None or not self.stabilised(sym):
                    continue
                r24 = self.ret(sym, 24)
                systemic = breadth >= BREADTH_MIN
                extreme = r24 is not None and r24 <= EXTREME_24H
                if not (systemic or extreme or pullback_regime):
                    continue
                vol = self.volatility(sym) or 0.02
                score = depth_flush / max(vol, 0.004)
                pool = state.depth_usd(sym) or 0.0
                candidates.append((score, pool, sym))
            candidates.sort(key=lambda t: (-t[0], -t[1], t[2]))
            for _score, _pool, sym in candidates:
                if open_seats >= SEAT_MAX:
                    break
                if self.seats_opened >= MAX_SEATS_WINDOW:
                    break
                if buy(sym, SEAT_FIRST * size_scale):
                    self.seat_entry[sym] = seq
                    self.seat_entry_px[sym] = state.close(sym)
                    self.topups_done[sym] = 0
                    self.seats_opened += 1
                    open_seats += 1

        # ---- guardrail probes ---------------------------------------------
        if seq >= PROBE_FROM and self.filled_trades + len(orders) \
                < TRADE_FLOOR:
            calm = sorted(
                (s for s in symbols if s not in sold and s not in held
                 and seq >= self.cooldown_until.get(s, -1)),
                key=lambda s: (self.volatility(s) or 9.9, s))
            for sym in calm[:2]:
                if buy(sym, PROBE_WEIGHT):
                    self.probe_exit[sym] = seq + PROBE_HOLD
                    self.seat_entry[sym] = seq
                    self.seat_entry_px[sym] = state.close(sym)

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
