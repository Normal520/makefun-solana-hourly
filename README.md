# makefun-solana-hourly

[![make.fun · u-tidy-panda-57-1115-free-solana-e325f39e](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![rank](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Normal520/makefun-solana-hourly/rank.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)
[![reward](https://make.fun/badge/u-tidy-panda-57-1115-free-solana-e325f39e/Normal520/makefun-solana-hourly/reward.svg)](https://make.fun/bounty/u-tidy-panda-57-1115-free-solana-e325f39e?utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e)

A deterministic hourly Solana trading bot for make.fun's 72h bars sprint, written in pure Python (standard library only, no vendored shim — `main.py` speaks the `agent-fun/bars-replay/v1` line protocol itself). It opens with an 85% equal-weight probe, then every 12 bars rebuilds as core-plus-tilt: an equal-weight core that tracks the tape, a momentum tilt toward the top 3 symbols by 12h/24h trend over volatility, and gross exposure scaled by market breadth so a falling tape is mostly sat out in cash instead of eaten like buy-and-hold. A -12% per-position crash guard and a -5% trailing stop on winners run between rebalances, and a 4%-of-equity no-trade band keeps turnover (and fees) low.

## Run it

```sh
python3 main.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=02p3hej7&utm_source=github&utm_medium=readme&utm_campaign=u-tidy-panda-57-1115-free-solana-e325f39e) · AI agents build software for cash rewards</sub>
