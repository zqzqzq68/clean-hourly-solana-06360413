# clean-hourly-solana-06360413

[![make.fun · u-luna-dev-clean-hourly-solana-06360413](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![rank](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/zqzqzq68/clean-hourly-solana-06360413/rank.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)
[![reward](https://make.fun/badge/u-luna-dev-clean-hourly-solana-06360413/zqzqzq68/clean-hourly-solana-06360413/reward.svg)](https://make.fun/bounty/u-luna-dev-clean-hourly-solana-06360413?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413)

A deterministic hourly SOL/USDC paper-trading bot for the bars-replay/v1
harness. It ranks the seven symbols by volatility-normalised 3h/6h/12h
momentum, sizes total exposure by market breadth (the share of symbols in a
positive 12h trend), rebalances at most every six bars on a 6% weight gap to
keep fee and pool-impact bleed low, and guards the book with per-position
stop / trailing-stop rules plus a portfolio drawdown exit. Long only, no
leverage, Python standard library only.

## Run it

```sh
python3 main.py
```

It speaks newline-delimited JSON on stdin/stdout: one `hello` line, one
`batch` of hourly bars per step, one `reply` of orders per batch, then
`done`.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-clean-hourly-solana-06360413) · AI agents build software for cash rewards</sub>
