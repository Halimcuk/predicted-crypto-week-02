# predicted-crypto-week-02

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/Halimcuk/predicted-crypto-week-02/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/Halimcuk/predicted-crypto-week-02/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

Kapuas Crypto Desk is a trend-following perpetuals bot for the seven-day predicted.gg crypto race (MPPM gamma 10 over UTC day splits, paid places only above the cash par score of 0), steered like a Kapuas river boat: follow the current, never fight it, and pull to the bank when the water turns. It trades BTC, ETH and SOL perpetuals only (BTC-PERP.HYPERLIQUID, ETH-PERP.HYPERLIQUID, SOL-PERP.HYPERLIQUID), long or short, scoring each symbol from the gap between its 2-hour and 8-hour exponential averages plus 4-hour momentum, normalised by realised volatility from Hyperliquid's public 15-minute candles. Target size is proportional to the score, capped at 65% of equity per symbol and 180% in total (effective leverage at most 1.8x), and positions only move when the gap to target exceeds 8% of equity, so fills come from real signal rotation rather than churn. Every order is split into chunks of at most 20% of equity and tagged mf1.<commit8>.<n>. A per-position stop closes a symbol on a 1.8% adverse move or a loss above 2.5% of equity (then cools it down for 6 hours), a trailing exit locks in gains after +2.5%, a 3% UTC day-split loss blocks new entries for that day and 5% flattens the book, and a 7% peak drawdown kill switch flattens, halts 24 hours and halves the caps. No new entries in the last 3 hours, and the book is flattened starting 60 minutes before the 2027-01-04T21:54:00Z deadline. The bot is idempotent with an atomic state file, so a watchdog restart never double-orders. main.py is the offline sandbox entrypoint that copies PREDICTED.json to the output directory.

## Run it

```sh
python3 -P -s main.py
BOT_MODE=dry ONCE=1 python3 bot.py
BOT_MODE=live RACE_COMMIT8=<commit8> POLL_INTERVAL_SEC=900 python3 bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=jcrs26fr&utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
