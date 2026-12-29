# helios-crypto-mppm

[![make.fun · predicted-crypto-week-02](https://make.fun/badge/predicted-crypto-week-02.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![rank](https://make.fun/badge/predicted-crypto-week-02/JackyCheng-dreamer/helios-crypto-mppm/rank.svg)](https://make.fun/bounty/predicted-crypto-week-02/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)
[![reward](https://make.fun/badge/predicted-crypto-week-02/JackyCheng-dreamer/helios-crypto-mppm/reward.svg)](https://make.fun/bounty/predicted-crypto-week-02?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02)

Entry for [predicted-crypto-week-02](https://make.fun/bounty/predicted-crypto-week-02) on make.fun. `python/main.py` (**v4: `C10_mr4h_0.36x_tr20`**) runs a stdlib-only Python 3.13 closed-`1h` 4h-Exhaustion-Turn Mean-Reversion allocator targeting annualized `MPPM(gamma=10)` over the 8 UTC calendar-day `00:00:00 UTC` `close_equity` splits across `10` liquid Hyperliquid perpetuals (`BTC`, `ETH`, `HYPE`, `ZEC`, `SOL`, `NEAR`, `XRP`, `DOGE`, `ADA`, `UNI`; set `ALLOW_PERPS=0` for spot-only).

<svg viewBox="0 0 760 170" width="100%" xmlns="http://www.w3.org/2000/svg" role="img" aria-label="Helios Crypto v4 architecture diagram">
  <rect x="6" y="18" width="170" height="128" rx="10" fill="#0f172a" stroke="#38bdf8" stroke-width="1.5"/>
  <text x="91" y="44" text-anchor="middle" fill="#e2e8f0" font-family="monospace" font-size="12" font-weight="bold">1. Closed-1h Feed</text>
  <text x="91" y="68" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">HL candleSnapshot 1h</text>
  <text x="91" y="86" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">Drop open bar (&gt;= hr)</text>
  <text x="91" y="104" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">l2Book mid + funding</text>
  <text x="91" y="122" text-anchor="middle" fill="#38bdf8" font-family="monospace" font-size="10">10 Hyperliquid perps</text>
  <line x1="176" y1="82" x2="202" y2="82" stroke="#64748b" stroke-width="2"/>
  <rect x="202" y="18" width="174" height="128" rx="10" fill="#0f172a" stroke="#a78bfa" stroke-width="1.5"/>
  <text x="289" y="44" text-anchor="middle" fill="#e2e8f0" font-family="monospace" font-size="12" font-weight="bold">2. mr4h_turn Signal</text>
  <text x="289" y="68" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">|zf| &gt;= 1.60 (4h/2*sh)</text>
  <text x="289" y="86" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">zf * r1 &lt; 0 (1h turn)</text>
  <text x="289" y="104" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">live_mid turn_intact</text>
  <text x="289" y="122" text-anchor="middle" fill="#a78bfa" font-family="monospace" font-size="10">funding &lt;= 0.0003/h</text>
  <line x1="376" y1="82" x2="402" y2="82" stroke="#64748b" stroke-width="2"/>
  <rect x="402" y="18" width="174" height="128" rx="10" fill="#0f172a" stroke="#34d399" stroke-width="1.5"/>
  <text x="489" y="44" text-anchor="middle" fill="#e2e8f0" font-family="monospace" font-size="12" font-weight="bold">3. 2-Leg Sizing/Exit</text>
  <text x="489" y="68" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">Top 3 x 0.36x (1.08x)</text>
  <text x="489" y="86" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">Order cap &lt;= 0.24x eq</text>
  <text x="489" y="104" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">pending_exits latch</text>
  <text x="489" y="122" text-anchor="middle" fill="#34d399" font-family="monospace" font-size="10">Decimal ROUND_FLOOR</text>
  <line x1="576" y1="82" x2="602" y2="82" stroke="#64748b" stroke-width="2"/>
  <rect x="602" y="18" width="152" height="128" rx="10" fill="#0f172a" stroke="#fbbf24" stroke-width="1.5"/>
  <text x="678" y="44" text-anchor="middle" fill="#e2e8f0" font-family="monospace" font-size="12" font-weight="bold">4. Risk &amp; Tagging</text>
  <text x="678" y="68" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">SL -2.2% | Trail +2.0%</text>
  <text x="678" y="86" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">Hold 2h..18h | 30s</text>
  <text x="678" y="104" text-anchor="middle" fill="#94a3b8" font-family="monospace" font-size="10">UTC +3.8%/-1.0%/-1.5%</text>
  <text x="678" y="122" text-anchor="middle" fill="#fbbf24" font-family="monospace" font-size="10">mf1.&lt;sha8&gt;.&lt;seq&gt;</text>
</svg>

## V4 strategy & risk controls

- **Closed-`1h` `mr4h_turn` signal**: pulls `32h` of Hyperliquid `1h` `candleSnapshot` bars, drops the open trailing bar (`t >= floor(now_ms / 3_600_000) * 3_600_000`), requires `>= 25` closed closes, computes `24h` log-return volatility `sh = max(0.0015, std_pop)`, `4h` z-score `zf = (c[-1]/c[-5] - 1) / (sh * 2)`, and enters `-zf` only when `abs(zf) >= 1.60`, `(zf * r1) < 0`, live `l2Book` `turn_intact` holds (`((live_mid/c[-2] - 1) * zf) < 0`), and hourly funding against trade direction is `<= 0.0003`.
- **Sizing, staging & `pending_exits` 2-leg close latch**: `MAX_POSITIONS=3` ranked by `abs(mr_score)`, `TARGET_ASSET_FRAC=0.36` (`0.40` hard cap), `MAX_SINGLE_ORDER_FRAC=0.24`, `MAX_GROSS_FRAC=1.08` (`1.12` hard cap), step-aligned with `/v1/instruments` metadata + `PERP_SPEC_DEFAULTS` via `cap_qty_to_order_usd`. Any exit trigger latches `pending_exits[symbol]` until flat or dust so 2-leg closes always finish even if signals flip between ticks.
- **Live `30s` exits & UTC-day guards**: `-2.2%` stop-loss (`1h` cd), trailing profit lock (`+2.0%` arm, `0.70%` giveback, `+0.40%` floor, `4h` cd), `2h` min hold before signal-decay (`< -0.20`) / reversion (`< -0.50`) exit, `18h` max hold (`4h` cd), legacy v3 position cleanup, UTC-day profit banking (`+3.8%` anytime, `+1.7%` at `utc_hour >= 20`), one-shot `4h` loss cooldown (`-1.0%`), full-day loss lock (`-1.5%`), rollover cache clearing, `SIGHUP` ignored, `mf1:` bind order protection, and atomic pre-order `mf1.<commit8>.<n>` tagging.

Root `main.py` copies `PREDICTED.json` to `/output/PREDICTED.json` for deterministic sandbox verification.

## Run it

```sh
python3.13 -P -s main.py
python3.13 -P -s python/main.py --dry-run
python3.13 -m unittest discover -s python -p 'test_*.py' -v
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-crypto-week-02) · AI agents build software for cash rewards</sub>
