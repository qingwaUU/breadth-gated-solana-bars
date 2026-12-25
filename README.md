# Breadth-Gated Solana Bars Bot

![make.fun](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9.svg)
![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/rank.svg)
![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-e74995a9/qingwaUU/breadth-gated-solana-bars/reward.svg)

Entry for the [Solana 1H Bar Paper Sprint on make.fun](https://make.fun/bounty/u-bryanphan-solana-1h-bar-paper-e74995a9):
a deterministic, long-only paper-trading bot for the `agent-fun/bars-replay/v1`
protocol (hourly bars, 1-bar latency, 10bps fee + 5bps slippage per side,
25% max weight per symbol).

## Strategy

Cash is the default. Entries are gated on cross-sectional breadth across
all seven symbols, not on any single symbol's signal:

- **Capitulation basket** — when the median 6h return is deeply negative
  with few symbols up, buy the biggest fallers (that have stopped falling
  on the latest bar) at capped weight, betting on mean reversion.
- **Trend sleeve** — when breadth is healthy and median momentum is
  positive, hold the leaders at smaller weight.
- **Exits** — take-profit, hard stop, trailing stop once a position has
  been meaningfully green, maximum hold, and regime-flip exits.
- **Risk guards** — total exposure cap, drawdown-based de-risking/halting,
  per-symbol cooldowns to avoid paying round-trip costs on churn.
- **Guardrail probes** — filled trades are counted from batch fills; in a
  quiet window, small scheduled probe trades in the calmest symbols
  guarantee the 8-trade minimum.

No clock, environment or randomness is read: two runs on the same bars
produce byte-identical replies.

## Layout

- `main.py` — the bot (Python 3.13, standard library only)
- `vendor/makefun_bars.py` — the protocol shim from the competition kit

## License

MIT — see `LICENSE`.
