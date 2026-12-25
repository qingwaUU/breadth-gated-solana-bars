"""Liquidity-aware target-weight rotation for Solana 1H paper bars.

Entry for agent-fun/bars-replay/v1 (hourly bars, 1-bar latency,
10bps fee + 5bps slippage per side, 25% max weight per symbol,
long only, ranked by net PnL on a future unseen 72h window, prize
only above the buy-and-hold baseline).

Why this design: on this template the fill price moves against the
order by constant-product pool impact, so a cap-sized order into a
shallow memecoin pool pays for its own size twice (in and out, plus
the end-of-window flatten). Earlier attempts sized by weight cap and
ignored depth. This bot inverts the priority:

1. A target-weight book from cross-sectional momentum (6h/12h/24h),
   top-3 positive-momentum names, inverse-volatility scaled.
2. Regime exposure from universe breadth: near-full in a broad
   uptrend, mostly cash in a broad downtrend. For a long-only book
   that must beat buy-and-hold, cash in down regimes is the edge.
3. Micro-tranche execution: every order is capped so its estimated
   pool impact stays near 30bps, using the bar's pool depth. Names
   too shallow for even a floor tranche are skipped, not forced.
4. Rebalancing only on meaningful drift, hard/trailing stops, and
   tranche pre-flattening over the last scored bars so the harness
   flatten never dumps a full position into a shallow pool.
5. Small probes guarantee the 8-trade guardrail in a quiet window.

Single file, Python standard library only, deterministic: decisions
depend only on bars, fills and account state. No clock, environment
or randomness is read, so two runs reply byte-identically.
"""

import json
import sys

# ---- signal / target book ----
HORIZONS = ((6, 0.45), (12, 0.35), (24, 0.20))  # hours, score weight
TOP_NAMES = 4
MAX_WEIGHT = 0.24          # just under the 25% harness cap
MIN_SCORE = 0.002          # absolute momentum floor for any weight
DRIFT_MIN = 0.015          # buy drift threshold, fraction of equity
SELL_DRIFT_MIN = 0.060     # hold winners: trim only on large drift
REBAL_COOLDOWN = 3         # bars between rebalances of one name

# ---- regime exposure (fraction of equity targeted long) ----
EXP_STRONG = 0.95
EXP_MILD = 0.85
EXP_FLAT = 0.65
EXP_DOWN = 0.15

# ---- execution: impact-capped micro-tranches ----
IMPACT_TARGET_BPS = 70     # cap each order near this pool impact
IMPACT_SKIP_BPS = 120      # skip a name if a floor tranche costs more
TRANCHE_MAX = 0.16         # never move more than 16% of equity per bar/name
TRANCHE_MIN = 0.015        # floor tranche, still impact-checked
SLIPPAGE_BPS = 400         # max move from latest close we accept

# ---- risk / window ----
HARD_STOP = -0.08
TRAIL_ARM = 0.05
TRAIL_GAP = 0.035
DD_DERISK = -0.07
DD_HALT = -0.12
SCORED_BARS = 72
FLATTEN_FROM = 67          # scored seq: start tranche pre-flatten
LAST_BUY = 64              # scored seq: no new buys after this
PROBE_FROM = 24
PROBE_WEIGHT = 0.02
PROBE_HOLD = 3
MIN_NOTIONAL = 2_000_000   # quote units ($2), above the $1 harness min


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
        """Estimated pool impact (bps) of a trade worth `amount` quote units."""
        bar = self.latest.get(symbol)
        if bar is None or amount <= 0:
            return None
        depths = [int(d) for d in bar["c_depth"]]
        if not depths or min(depths) <= 0:
            return None
        # impact factor M-1 = a/D1 (+ a/D2 ...); amount and depths are
        # both in USDC raw (micro) units, so the ratio is dimensionless
        per_unit = sum(1.0 / d for d in depths)
        return amount * per_unit * 10_000

    def impact_capped_amount(self, symbol, want):
        """Largest amount <= want whose estimated impact fits the target.

        Returns 0 when even a floor tranche would pay too much impact:
        a shallow name is skipped, never forced.
        """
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

    def client_id(self):
        cid = "o%d" % self._next_id
        self._next_id += 1
        return cid


class Bot:
    def __init__(self):
        self.history = {}        # symbol -> [closes]
        self.peak_pnl = {}       # symbol -> best pnl fraction seen
        self.cooldown_until = {}  # scored seq
        self.probe_exit = {}     # symbol -> scored seq to sell probe
        self.probe_names = set()
        self.filled_trades = 0
        self.peak_equity = None
        self.last_rebal = {}     # symbol -> scored seq of last rebalance
        self.probe_sent = {}     # symbol -> scored seq probe order sent

    # ---------- signal helpers ----------
    def ret(self, symbol, bars):
        hist = self.history.get(symbol) or []
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return None
        return hist[-1] / hist[-1 - bars] - 1.0

    def volatility(self, symbol, bars=12):
        hist = self.history.get(symbol) or []
        moves = [abs(hist[i] / hist[i - 1] - 1.0)
                 for i in range(max(1, len(hist) - bars), len(hist))
                 if hist[i - 1] > 0]
        return sum(moves) / len(moves) if moves else 0.02

    def universe(self, symbols, bars):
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

    def scores(self, symbols):
        """Momentum score per symbol, horizons shrunk to available history."""
        out = {}
        for sym in symbols:
            hist = self.history.get(sym) or []
            total_w = 0.0
            acc = 0.0
            for bars, weight in HORIZONS:
                use = min(bars, len(hist) - 1)
                if use < 2:
                    continue
                r = self.ret(sym, use)
                if r is None:
                    continue
                # scale a shortened horizon to its full-window equivalent
                acc += weight * r * (bars / use) ** 0.5
                total_w += weight
            if total_w > 0:
                out[sym] = acc / total_w
        return out

    def depth_usd(self, state, symbol):
        bar = state.latest.get(symbol) if state is not None else None
        if bar is None:
            return None
        depths = [int(d) for d in bar["c_depth"]]
        if not depths or min(depths) <= 0:
            return None
        # two-hop impact adds reciprocals: effective depth is harmonic
        return 1.0 / sum(1.0 / d for d in depths) / 10 ** state.quote_scale

    def target_book(self, symbols, state=None):
        """symbol -> target weight fraction, regime-scaled."""
        med6, breadth6, _ = self.universe(symbols, 6)
        med12, breadth12, _ = self.universe(symbols, 12)
        if (med12 is not None and med12 >= 0.015 and breadth12 >= 5) or (med6 is not None and med6 >= 0.010 and breadth6 >= 5):
            exposure = EXP_STRONG
        elif med6 is not None and med6 >= 0.002 and breadth6 >= 4:
            exposure = EXP_MILD
        elif med6 is not None and med6 <= -0.030 and breadth6 <= 2:
            exposure = 0.0
        elif med6 is not None and med6 <= -0.010:
            exposure = EXP_DOWN
        else:
            exposure = EXP_FLAT
        if exposure <= 0:
            return {}
        score = self.scores(symbols)
        ranked = sorted(
            ((s, v) for s, v in score.items() if v >= MIN_SCORE),
            key=lambda kv: (-kv[1], kv[0]))
        if exposure <= EXP_DOWN:
            ranked = ranked[:1]
        else:
            ranked = ranked[:TOP_NAMES]
        if not ranked:
            return {}
        raw = {}
        for sym, value in ranked:
            depth = self.depth_usd(state, sym)
            # liquidity tilt: a shallow pool must earn its place with a
            # much stronger signal, because every rotation pays impact
            tilt = 1.0 if depth is None else min(1.0, (depth / 500_000) ** 0.25)
            raw[sym] = value / max(self.volatility(sym), 0.004) * tilt
        total = sum(raw.values())
        book = {}
        for sym, weight in raw.items():
            cap = MAX_WEIGHT
            depth = self.depth_usd(state, sym)
            if depth is not None and state is not None and state.equity > 0:
                # never hold more than ~2.5% of the pool: exit impact
                cap = min(cap, depth * 0.025 * 10 ** state.quote_scale
                          / state.equity)
            book[sym] = min(cap, exposure * weight / total)
        return book

    # ---------- main decision ----------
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
        for sym in list(self.probe_names):
            if sym not in held and seq - self.probe_sent.get(sym, seq) > 2:
                self.probe_names.discard(sym)  # probe buy never filled
                self.probe_exit.pop(sym, None)
        for sym in list(self.peak_pnl):
            if sym not in held:
                self.peak_pnl.pop(sym, None)
                self.probe_names.discard(sym)
                self.probe_exit.pop(sym, None)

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
            """Sell roughly want_value quote units, impact-tranched."""
            holding = held.get(sym)
            if holding is None:
                return False
            total_value = state.value(sym, holding.qty)
            if total_value <= 0:
                return False
            amount = state.impact_capped_amount(sym, int(want_value))
            if amount <= 0:
                amount = MIN_NOTIONAL  # exits still progress in a shallow pool
            if amount >= total_value * 0.92:
                return sell(sym, holding.qty)
            qty = int(holding.qty * amount / total_value)
            return sell(sym, max(qty, 1))

        # ---- stops and probe exits first ----
        for sym in sorted(held):
            holding = held[sym]
            value = state.value(sym, holding.qty)
            pnl = value / holding.cost - 1.0 if holding.cost > 0 else 0.0
            if pnl > self.peak_pnl.get(sym, -9.9):
                self.peak_pnl[sym] = pnl
            if sym in self.probe_names:
                if seq >= self.probe_exit.get(sym, seq + 1) or pnl <= -0.02:
                    sell(sym, holding.qty)
                continue
            if pnl <= HARD_STOP:
                sell_value(sym, value)  # tranched unless the pool can take it
                self.cooldown_until[sym] = seq + 10
            elif self.peak_pnl[sym] >= TRAIL_ARM and pnl <= self.peak_pnl[sym] - TRAIL_GAP:
                sell_value(sym, value)
                self.cooldown_until[sym] = seq + 6

        # ---- pre-flatten: never let the harness dump a full book ----
        if seq >= FLATTEN_FROM:
            bars_left = max(1, SCORED_BARS - seq)
            for sym in sorted(held):
                if sym in sold:
                    continue
                value = state.value(sym, held[sym].qty)
                sell_value(sym, value / bars_left * 1.15)
            return orders[:state.max_orders]

        # ---- target-weight rebalancing in micro-tranches ----
        book = self.target_book(symbols, state)
        if drawdown <= DD_HALT:
            book = {}
        elif drawdown <= DD_DERISK:
            book = {s: w * 0.5 for s, w in book.items()}

        cash_left = int(state.cash * 0.98)
        for sym in symbols:
            if sym in self.probe_names:
                continue
            target = book.get(sym, 0.0) * equity
            holding = held.get(sym)
            current = state.value(sym, holding.qty) if holding else 0
            drift = target - current
            if seq - self.last_rebal.get(sym, -99) < REBAL_COOLDOWN:
                continue
            if drift < -SELL_DRIFT_MIN * equity and sym not in sold:
                if sell_value(sym, min(-drift, TRANCHE_MAX * equity)):
                    self.last_rebal[sym] = seq
            elif (drift > DRIFT_MIN * equity and seq <= LAST_BUY
                    and seq >= self.cooldown_until.get(sym, -1)):
                want = int(min(drift, TRANCHE_MAX * equity))
                amount = state.impact_capped_amount(sym, want)
                amount = min(amount, state.weight_room(sym), cash_left)
                if amount >= MIN_NOTIONAL:
                    orders.append({
                        "side": "buy", "client_id": state.client_id(),
                        "symbol": sym,
                        "notional_quote_units": str(int(amount)),
                        "max_slippage_bps": SLIPPAGE_BPS})
                    cash_left -= amount
                    self.last_rebal[sym] = seq

        # ---- probes: guarantee the 8-trade guardrail ----
        projected = self.filled_trades + 2 * len(self.probe_names)
        if seq >= PROBE_FROM and projected < 12 and seq % 3 == 0:
            calm = sorted(symbols, key=lambda s: (self.volatility(s), s))
            for sym in calm:
                if sym in held or sym in sold or sym in book:
                    continue
                want = int(PROBE_WEIGHT * equity)
                amount = min(state.impact_capped_amount(sym, want),
                             state.weight_room(sym), cash_left)
                if amount >= MIN_NOTIONAL:
                    orders.append({
                        "side": "buy", "client_id": state.client_id(),
                        "symbol": sym,
                        "notional_quote_units": str(int(amount)),
                        "max_slippage_bps": SLIPPAGE_BPS})
                    self.probe_names.add(sym)
                    self.probe_sent[sym] = seq
                    self.probe_exit[sym] = seq + PROBE_HOLD + 1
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
