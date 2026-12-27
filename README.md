# hourly-sol-usdc-dec27-makefun

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-99f57764](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-99f57764) [![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/lings-andreycho/hourly-sol-usdc-dec27-makefun/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764/leaderboard) [![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-99f57764/lings-andreycho/hourly-sol-usdc-dec27-makefun/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764)

Entry for the make.fun bounty [Hourly SOL/USDC Paper Trading Challenge (Dec 27)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-99f57764).

Deterministic paper-trading bot for `agent-fun/bars-replay/v1`: 18-bar
Donchian breakout entries and trend-filtered dip entries over the seven
symbols, best four held, tight stop/trailing exits, half taken at +10%,
late-window de-risk trim. Long only, no chasing vertical spikes.

## Run

```sh
python3 main.py
```

Speaks the bars-replay line protocol on stdin/stdout (hello, batch, done).

## License

MIT
