# Solana 72h Hourly Bars Bot

[![make.fun competition](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Alhazard29/solana-72h-bars-20261217/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Alhazard29/solana-72h-bars-20261217/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)

Entry for the make.fun bounty: https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e

## Strategy

A long-only cross-sectional momentum bot for hourly Solana-ecosystem bars.
Each bar it blends 3/6/12-hour log momentum, confirms direction with an
EMA8/EMA24 trend filter, and divides by recent hourly volatility so calm
climbers outrank jumpy ones. It holds at most the top four qualifying
symbols (positive score, trend, and momentum required; incumbents get a
small hysteresis bonus so positions do not churn on noise), sized
inverse-volatility under a 24.5% per-symbol cap with overflow
redistributed to the names that still have room.

Total exposure follows market breadth: a broad uptrend invests about 95%
of equity, a mixed tape about 45%, and a broad downtrend keeps only
5-20% invested so the drawdown guardrail is respected by sitting in
cash. Rebalances run every 8 bars (every 4 until 12 trades are on the
board) with a deadband against micro-adjustments, fresh entries are
staged at 70% of target, and every position carries a -6% trailing stop
from its peak plus a -7% hard stop versus cost, followed by a 10-bar
cooldown. If the regime cap collapses far below current exposure the bot
de-risks immediately instead of waiting for the next rebalance. Buys are
funded from current cash only, dust orders are skipped, and a small
guardrail probe keeps the trade count above the minimum when nothing
qualifies for a long stretch.

The bot is deterministic and uses only the Python standard library: no
clock, environment, randomness, or network access.

## Run

```sh
python3 main.py
```

It speaks the bars-replay/v1 line protocol on stdin/stdout: a `hello`
message, then `batch` messages answered with one `reply` line each,
until `done`.

Referral code: 4zhb3zrh
