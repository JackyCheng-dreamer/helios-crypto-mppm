# helios-crypto-mppm

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/JackyCheng-dreamer/helios-crypto-mppm/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/JackyCheng-dreamer/helios-crypto-mppm/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

Entry for [predicted-crypto-week-02](https://make.fun/bounty/predicted-crypto-week-02) on make.fun. `python/main.py` runs a stdlib-only Python 3.13 spot crypto allocator targeting annualized `MPPM(gamma=10)` with Kraken quote health guards, multi-horizon trend hysteresis, fractional Merton sizing capped at `8%` per asset / `32%` gross exposure, stop-loss cooldowns, trailing drawdown circuit breakers, and `100%` `mf1.<commit8>.<n>` order tagging. Root `main.py` copies `PREDICTED.json` to `/output/PREDICTED.json` for deterministic sandbox verification.

## Run it

```sh
python3.13 -P -s main.py
python3.13 -P -s python/main.py --dry-run
python3.13 -m unittest python/test_bot.py -v
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
