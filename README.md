# Breadth-Seat Washout Auction — Solana 1H Bars

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/reward.svg)

Entry for the [Solana 1H Bar Paper Sprint on make.fun](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9):
a deterministic, long-only paper-trading bot for the
`agent-fun/bars-replay/v1` protocol (hourly bars, 1-bar latency,
10bps fee + 5bps slippage per side, 25% max weight per symbol),
ranked by net PnL on a future unseen 72h window, with prizes only
above the buy-and-hold baseline.

## Strategy (att5)

The dev leaderboard is topped by schedule fitting that cannot run
on the unseen final window; the causal lane that prints is washout
buying at near-cap size. Earlier attempts held a trend core that
dragged, sniped too small and too selectively, or chased momentum.
Att5 is a single lane with seat-auction mechanics:

- **No trend core** — cash is the default; capital enters only
  through washout seats.
- **Breadth gate** — seats open only when at least 40% of the
  universe is down over 24h (a systemic flush), or one name is
  extreme (down at least 10% in 24h), and never while the universe
  3h median is still collapsing.
- **Seat auction** — names flushed at least 5% in 24h or 9% in 72h
  that have stopped falling compete on volatility-normalised flush
  depth for up to four seats.
- **Near-cap staged sizing** — 12% first, then +6% top-ups at +2h
  and +5h only while price is still at or below entry +1% and
  stabilised; seats cap at 24% and top-ups never chase.
- **Decaying take-profit** — the hurdle falls with age (7% up to
  6h, 5% to 14h, 3% after), plus a +4% trailing lock with 1.25%
  giveback, a -6% hard stop and a 24-36h time exit.
- **Depth-aware execution** — orders impact-capped from the bar's
  `c_depth`, positions capped near 3% of pool depth, tranche
  pre-flattening over the last scored bars, drawdown guard, and
  small guardrail probes for the 8-trade minimum.

Single file, Python 3.13 standard library only, self-contained
protocol layer. No clock, environment or randomness is read: two
runs on the same bars produce byte-identical replies.

## Layout

- `main.py` — the bot, including its bars-replay protocol layer

## License

MIT — see `LICENSE`.
