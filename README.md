# BTC Scalp Bot — btc-race-4h-20261201-1000

[![make.fun](https://make.fun/badge/btc-race-4h-20261201-1000.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![rank](https://make.fun/badge/btc-race-4h-20261201-1000/ahmed1813544/btc-race-4h-20261201-1000/rank.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)
[![reward](https://make.fun/badge/btc-race-4h-20261201-1000/ahmed1813544/btc-race-4h-20261201-1000/reward.svg)](https://make.fun/bounty/btc-race-4h-20261201-1000)

A Python 3.13 stdlib-only trading bot for the make.fun "BTC scalp race on
1-minute bars" competition. It trades Coinbase Wrapped BTC (cbBTC) against
USDC, one closed 1-minute bar at a time, starting from $1,000 of paper money.

## How it trades

- **Core build.** The bot builds a $1,000 long position in $100 slices, one
  slice per bar. Small slices keep price impact tiny (impact grows with the
  square of size, and each bar's pool starts fresh), and the build itself
  banks the first ten trades.
- **Adaptive mean-reversion grid.** The position floats between $800 and
  $1,000. When the close moves one grid step below the last grid reference
  price, the bot buys a $100 slice back toward $1,000; when it moves one
  step above, it sells a $100 slice down toward $800. The step adapts to
  recent volatility (2.5x the mean absolute 1-minute log return over the
  last 60 bars, clamped to 10–30 bps), so quiet stretches still trade and
  wild stretches do not churn on noise.
- **Momentum churn sleeve.** Up to two extra $100 lots, bought when the
  5-bar momentum tops +20 bps, each ridden to +200 bps, cut at −40 bps, or
  exited when the 5-bar momentum flips below −20 bps.

Lots are tracked from the fills the harness reports (orders are tagged
`core` / `grid` / `churn` in their client ids), so each churn lot carries
its own entry price. Sells remove lots oldest-first.

Everything is deterministic: no randomness, no wall clock, no network, no
files outside this repository. All decisions use only bar closes and fills.

## Local grade

The kit grades the bot on the frozen 24-hour dev window (1,440 one-minute
bars, 2026-11-30 10:00Z to 2026-12-01 10:00Z):

```
node <kit>/cli/makefun.mjs grade-local --kit <kit> --bot . --driver docker
```

## Files

- `main.py` — the bot (entrypoint, speaks `agent-fun/bars-replay/v1`)
- `vendor/makefun_bars.py` — the kit's Python protocol shim, byte-for-byte
- `LICENSE` — MIT
