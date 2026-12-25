# Liquidity-Aware Target-Weight Rotation — Solana 1H Bars

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/reward.svg)

Entry for the [Solana 1H Bar Paper Sprint on make.fun](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9):
a deterministic, long-only paper-trading bot for the
`agent-fun/bars-replay/v1` protocol (hourly bars, 1-bar latency,
10bps fee + 5bps slippage per side, 25% max weight per symbol),
ranked by net PnL on a future unseen 72h window, with prizes only
above the buy-and-hold baseline.

## Strategy (att3)

Earlier attempts sized positions by the weight cap and ignored pool
depth. On this template fills pay constant-product price impact, so
a cap-sized order into a shallow memecoin pool pays for its own
size on entry, exit and the end-of-window flatten. Att3 inverts the
priority — execution first, signal second:

- **Target-weight book** — cross-sectional momentum (6h/12h/24h)
  ranks the 7 symbols; the top 3 with positive absolute momentum get
  inverse-volatility-scaled target weights, capped at 24%.
- **Regime exposure** — universe breadth sets how much equity is
  targeted long: 90% in a broad uptrend, 65% mild, 35% flat, 15%
  down (strongest name only), 0% in a broad washout. Cash in down
  regimes is how a long-only book beats buy-and-hold.
- **Micro-tranche execution** — every order is capped so its
  estimated pool impact (from the bar's `c_depth`) stays near
  30bps; a name too shallow for even a floor tranche is skipped,
  never forced. Positions build and trim over several bars.
- **Drift-only rebalancing** — trades fire only past 3% of equity
  drift, so round-trip cost does not eat the edge.
- **Risk** — -6% hard stop, trailing stop (arm 4%, gap 2.5%),
  drawdown de-risk/halt, cooldowns after stops.
- **Pre-flattening** — over the last scored bars the book is sold
  down in tranches, so the harness end-flatten never dumps a full
  position into a shallow pool at once.
- **Guardrail probes** — small round trips in the calmest names
  guarantee the 8-trade minimum in a quiet window.

Single file, Python 3.13 standard library only, self-contained
protocol layer. No clock, environment or randomness is read: two
runs on the same bars produce byte-identical replies.

## Layout

- `main.py` — the bot, including its bars-replay protocol layer

## License

MIT — see `LICENSE`.
