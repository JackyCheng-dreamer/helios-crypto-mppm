# helios-crypto-mppm

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/JackyCheng-dreamer/helios-crypto-mppm/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/JackyCheng-dreamer/helios-crypto-mppm/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

Entry for [predicted-crypto-week-02](https://make.fun/bounty/predicted-crypto-week-02) on make.fun. `python/main.py` (v2) runs a stdlib-only Python 3.13 bidirectional crypto allocator targeting annualized `MPPM(gamma=10)` over the 8 highest-volume Hyperliquid perpetuals (`BTC`, `ETH`, `HYPE`, `ZEC`, `SOL`, `NEAR`, `XRP`, `DOGE`; set `ALLOW_PERPS=0` for spot-only).

## V2 strategy & risk controls

- **Zero-warmup `5m` seeding + live Hyperliquid feed**: seeds up to `60` historical `5m` candles from `https://api.hyperliquid.xyz/info` `candleSnapshot` (Kraken `OHLC` for spot), updates intra-bar using `l2Book` mid-prices and `metaAndAssetCtxs` funding/volume (`poll_sec=20`, `bar_sec=300`, `288` bars/day).
- **Signed positions & step-size execution**: parses signed `qty` (negative for shorts) with `avg_cost` priority, fetches `/v1/instruments?asset_class=crypto&limit=500` (fallback `PERP_SPEC_DEFAULTS`), floors quantities with `Decimal` `ROUND_FLOOR`, and sends perp orders with `qty` + `position_effect` (`open` / `close`) without direct long/short flips.
- **Bidirectional `MPPM(gamma=10)` risk discipline**: multi-horizon trend (`15m`/`45m`/`2h`, `entry_z=0.72`, `exit_z=0.05`, `min_trend_return=16 bps`, `max_daily_vol=0.22`), hourly funding guard (`±0.0003`), `-1.4%` hard stop-loss, trailing profit lock (`+0.75%` arm, `0.42%` giveback, `+0.28%` floor), 2-tranche staged entry (`60s` spacing), `8.5%` per-asset / `46%` gross caps (`<= 9.5%` / `50%` hard caps), `1.8%` DD throttle, `3.5%` DD flatten-and-halt, and `100%` `mf1.<commit8>.<n>` order tagging.

Root `main.py` copies `PREDICTED.json` to `/output/PREDICTED.json` for deterministic sandbox verification.

## Run it

```sh
python3.13 -P -s main.py
python3.13 -P -s python/main.py --dry-run
python3.13 -m unittest python/test_bot.py -v
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
