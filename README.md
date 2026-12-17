# Solana 72h Hourly Bars Bot

[![make.fun competition](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Alhazard29/solana-72h-bars-20261217/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Alhazard29/solana-72h-bars-20261217/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e)

Entry for the make.fun bounty [Free Solana Hourly Bars Sprint: 72h Net PnL (Top 10 Paid)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e).

A deterministic, long-only paper-trading strategy for hourly Solana bars
(agent-fun/bars-replay/v1): cross-sectional momentum (3h/6h/12h) plus an
EMA trend term, ranked across the universe and sized inversely to recent
volatility under the 25% weight cap. Total exposure scales with market
breadth, so the bot holds mostly cash in a broad downtrend and is mostly
invested in a broad uptrend. Positions carry a trailing stop and a hard
stop with a re-entry cooldown, and rebalancing uses a deadband so trading
fees do not eat the edge. Standard library only; no network, no clock, no
randomness.

## Run

```sh
python3 main.py
```

The bot speaks the bars-replay line protocol on stdin/stdout: it reads the
hello and hourly batch messages and replies with one orders line per batch.

Referral code: 4zhb3zrh
