# Sequential Near-Cap Ladder + Washout Rider — Solana 1H Bars

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/reward.svg)

Entry for the [Solana 1H Bar Paper Sprint on make.fun](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9):
a deterministic, long-only paper-trading bot for the `agent-fun/bars-replay/v1`
protocol (hourly bars, 1-bar latency, 10bps fee + 5bps slippage per side,
25% max weight per symbol), ranked by net PnL on a future 72h window.

## Strategy (att2)

Cash is the default; size is earned sequentially, never chased in one order:

- **Breadth-gated first tranches (~12-14%)** — a trend book when at least
  5 of 7 symbols rise together (median 6h >= +0.8% or median 12h >= +2%),
  leaders only if not already vertical; or a capitulation basket on a deep
  broad washout (median 6h <= -3%) whose fallers have stopped falling and
  the 3h median is stabilising, with a hard per-window name budget.
- **Sequential near-cap ladder** — +8% add tranches (max 2, target <=24%)
  only when the trend persists and the position is already winning.
- **Causal washout rider** — a held name dipped >=2.5% under cost while 3h
  breadth recovers gets exactly one add instead of a stop-out at the lows.
- **Patient exits** — 7% take-profit, -4.5% hard stop on blended cost,
  trailing stop (arm 3.5%, gap 2%), 30-bar max hold, regime-break exit,
  8-bar cooldowns, drawdown de-risk/halt.
- **Guardrail probes** — filled trades counted from fills; small probes in
  the calmest symbols guarantee the 8-trade minimum in a quiet window.
  Every buy is clipped by harness weight room under the 25% cap.

Local synthetic validation (200 regime windows: up/down/chop/crash-bounce/
moon, next-bar fills with fees): avg returns +13.3% / -5.4% / -1.5% /
+0.4% / +36.8%, max drawdown <=10.3%, trades >=15, orders <=7/bar.

No clock, environment or randomness is read: two runs on the same bars
produce byte-identical replies.

## Layout

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bars.py` — the protocol shim from the competition kit

## License

MIT — see `LICENSE`.
