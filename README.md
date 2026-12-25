# Patient Washout Sniper + Liquid Core — Solana 1H Bars

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/reward.svg)

Entry for the [Solana 1H Bar Paper Sprint on make.fun](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9):
a deterministic, long-only paper-trading bot for the
`agent-fun/bars-replay/v1` protocol (hourly bars, 1-bar latency,
10bps fee + 5bps slippage per side, 25% max weight per symbol),
ranked by net PnL on a future unseen 72h window, with prizes only
above the buy-and-hold baseline.

## Strategy (att4)

The dev leaderboard is topped by schedule fitting that cannot run
on the unseen final window; the causal lane that prints is washout
buying. Earlier attempts bought capitulation baskets broadly and
held bounces too long, or chased momentum and paid rotation
impact. Att4 inverts both:

- **Liquid core** — SOL/WETH/JITOSOL only, bought only while their
  own trend is up (12h return positive, price above the 24h mean),
  ~16% target each, exited on trend break. Participation so a
  rising window is not forfeited to cash.
- **Washout sniper** — a name down >=7% in 6h or >=11% in 12h that
  has stopped falling (bounce-confirm bar, no new 6h low) while the
  universe 3h median is no longer collapsing. First tranche 13%,
  one 8% add only on a further stabilised dip. At most 2 sniper
  names at once, 6 entries per window.
- **Fast bounce harvest** — +5% take-profit, trailing stop once
  +3.5% green, -6.5% hard stop, 16h max hold on sniper names.
- **Depth-aware execution** — orders impact-capped from the bar's
  `c_depth`, positions capped near 3% of pool depth, tranche
  pre-flattening over the last scored bars.
- **Guardrail probes** — small round trips in the calmest names
  guarantee the 8-trade minimum in a quiet window.

Single file, Python 3.13 standard library only, self-contained
protocol layer. No clock, environment or randomness is read: two
runs on the same bars produce byte-identical replies.

## Layout

- `main.py` — the bot, including its bars-replay protocol layer

## License

MIT — see `LICENSE`.
