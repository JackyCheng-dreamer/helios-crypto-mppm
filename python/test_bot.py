"""Offline unit test suite for predicted-crypto-week-02 v2 Python bot and sandbox entrypoint."""

from __future__ import annotations

from collections import deque
from contextlib import redirect_stdout
from email.message import Message
import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

BOT_PYTHON_DIR = Path(__file__).resolve().parent
BOT_ROOT_DIR = BOT_PYTHON_DIR.parent
if str(BOT_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_PYTHON_DIR))

import main as bot  # noqa: E402


def _make_trend_series(base: float = 100.0, bars: int = 28, drift: float = 0.0006, amp: float = 0.0004) -> list[float]:
    return [base * math.exp(drift * i + amp * math.sin(i * 0.7)) for i in range(bars)]


class TestMPPMAndDrawdown(unittest.TestCase):
    def test_mppm_zero_return_equals_zero(self) -> None:
        self.assertAlmostEqual(bot.compute_mppm([0.0] * 8, gamma=10.0), 0.0, places=12)

    def test_mppm_matches_closed_form_formula(self) -> None:
        rets = [0.01, -0.005, 0.008, 0.002, -0.003, 0.006, 0.004, 0.001]
        rfs = [0.0001] * len(rets)
        gamma = 10.0
        g_vals = [((1.0 + r) / (1.0 + rf)) ** (1.0 - gamma) for r, rf in zip(rets, rfs)]
        expected = (365.0 / (1.0 - gamma)) * math.log(sum(g_vals) / len(g_vals))
        actual = bot.compute_mppm(rets, rf_returns=rfs, gamma=gamma)
        self.assertAlmostEqual(actual, expected, places=9)

    def test_mppm_penalizes_variance_sharply(self) -> None:
        steady = [0.005] * 8
        volatile = [0.045, -0.035, 0.045, -0.035, 0.045, -0.035, 0.045, -0.035]
        self.assertAlmostEqual(sum(steady) / len(steady), sum(volatile) / len(volatile), places=12)
        score_steady = bot.compute_mppm(steady, gamma=10.0)
        score_vol = bot.compute_mppm(volatile, gamma=10.0)
        self.assertGreater(score_steady, 0.0)
        self.assertGreater(score_steady, score_vol)
        self.assertLess(score_vol, 0.0)
        self.assertLess(bot.compute_mppm(volatile, gamma=10.0), bot.compute_mppm(volatile, gamma=3.0))

    def test_mppm_liquidation_and_ruin_floors(self) -> None:
        self.assertEqual(bot.compute_mppm([0.02, 0.02], liquidations=1), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, -1.0]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, -1.25]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, 0.01], close_equities=[100.0, 0.0]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, 0.01], close_equities=[100.0, -5.0]), -100.0)

    def test_mppm_length_mismatch_raises(self) -> None:
        with self.assertRaises(ValueError):
            bot.compute_mppm([0.01, 0.02], rf_returns=[0.0])

    def test_max_drawdown_computation(self) -> None:
        self.assertEqual(bot.compute_max_drawdown([100.0, 105.0, 110.0]), 0.0)
        self.assertAlmostEqual(bot.compute_max_drawdown([100.0, 120.0, 108.0, 114.0]), 0.10, places=9)
        self.assertEqual(bot.compute_max_drawdown([100.0, 0.0, 50.0]), 1.0)

    def test_mppm_optimal_fraction_scales_and_caps(self) -> None:
        f_g3 = bot.compute_mppm_optimal_fraction(0.002, 0.0025, gamma=3.0, max_frac=0.095)
        f_g10 = bot.compute_mppm_optimal_fraction(0.002, 0.0025, gamma=10.0, max_frac=0.095)
        self.assertLess(f_g10, f_g3)
        f_high_vol = bot.compute_mppm_optimal_fraction(0.002, 0.0064, gamma=10.0, max_frac=0.095)
        self.assertLess(f_high_vol, f_g10)
        self.assertEqual(bot.compute_mppm_optimal_fraction(-0.001, 0.0025, gamma=10.0), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.001, 0.0, gamma=10.0), 0.0)
        self.assertLessEqual(bot.compute_mppm_optimal_fraction(1.0, 0.0001, gamma=1.0, max_frac=0.50), 0.095)


class TestCryptoGuardAndTagging(unittest.TestCase):
    def test_allow_perps_env_default_true_vs_explicit_false(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg, rejected = bot.load_config(bot.parse_args(["--dry-run"]))
            self.assertTrue(cfg.allow_perps)
            self.assertEqual(cfg.symbols, bot.DEFAULT_SYMBOLS)
            self.assertEqual(rejected, [])
            self.assertEqual(cfg.poll_sec, 20)
            self.assertEqual(cfg.bar_sec, 300)
        for truthy in ("1", "true", "TRUE", "yes", "Yes"):
            self.assertTrue(bot.parse_bool_env("ALLOW_PERPS", default=False, raw=truthy))
        for falsy in ("0", "false", "FALSE", "no", "No"):
            self.assertFalse(bot.parse_bool_env("ALLOW_PERPS", default=True, raw=falsy))
        with self.assertRaises(ValueError):
            bot.parse_bool_env("ALLOW_PERPS", default=True, raw="maybe")
        with patch.dict(os.environ, {"ALLOW_PERPS": "0"}, clear=True):
            with self.assertRaises(bot.CryptoGuardError):
                bot.load_config(bot.parse_args(["--dry-run"]))
            cfg_spot, rej_spot = bot.load_config(bot.parse_args(["--dry-run", "--symbols", "BTC-USD,BTC-PERP.HYPERLIQUID"]))
            self.assertFalse(cfg_spot.allow_perps)
            self.assertEqual(cfg_spot.symbols, ("BTC-USD",))
            self.assertEqual(rej_spot, ["BTC-PERP.HYPERLIQUID"])

    def test_crypto_symbol_allowlist_and_symbol_base(self) -> None:
        self.assertEqual(bot.symbol_base("BTC-PERP.HYPERLIQUID"), "BTC")
        self.assertEqual(bot.symbol_base("HYPE-PERP.HYPERLIQUID"), "HYPE")
        self.assertEqual(bot.symbol_base("BTC-USD"), "BTC")
        self.assertEqual(bot.symbol_base("AAPL"), "")
        for sym in ("BTC-PERP.HYPERLIQUID", "HYPE-PERP.HYPERLIQUID", "ZEC-PERP.HYPERLIQUID", "DOGE-PERP.HYPERLIQUID", "ALGO-USD", "ENA-USD"):
            self.assertTrue(bot.is_allowed_crypto_symbol(sym, allow_perps=True), f"Expected {sym} allowed")
        self.assertFalse(bot.is_allowed_crypto_symbol("BTC-PERP.HYPERLIQUID", allow_perps=False))
        for bad in ("AAPL", "NVDA", "SPY", "EUR-USD", "GBP-USD", "XAU-USD", "USDT-USD", "AAPL-USD", "TSLA-PERP.HYPERLIQUID"):
            self.assertFalse(bot.is_allowed_crypto_symbol(bad, allow_perps=True), f"Expected {bad} refused")

    def test_filter_crypto_universe_dedupes_and_rejects(self) -> None:
        accepted, rejected = bot.filter_crypto_universe(
            ["BTC-USD", "AAPL", "BTC-USD", "EUR-USD", "ETH-USD", "SOL-PERP.HYPERLIQUID"],
            allow_perps=False,
        )
        self.assertEqual(accepted, ("BTC-USD", "ETH-USD"))
        self.assertEqual(rejected, ["AAPL", "EUR-USD", "SOL-PERP.HYPERLIQUID"])

    def test_assert_crypto_order_refuses_out_of_class_and_bad_tag(self) -> None:
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "equity", "symbol": "BTC-PERP.HYPERLIQUID", "client_order_id": "mf1.deadbeef.1"}
            )
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "crypto", "symbol": "EUR-USD", "client_order_id": "mf1.deadbeef.1"}
            )
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "client_order_id": "mf1.deadbeef.1"},
                allow_perps=False,
            )
        with self.assertRaises(bot.TaggingError):
            bot.assert_crypto_order(
                {"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "client_order_id": "bad-id"}
            )
        bot.assert_crypto_order(
            {"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "client_order_id": "mf1.deadbeef.42"}
        )

    def test_commit8_validation_and_monotonic_persisted_counter(self) -> None:
        self.assertEqual(bot.validate_commit8("AbCdEf12"), "abcdef12")
        for bad in ("", "1234", "zzzzzzzz", "abcdef123"):
            with self.assertRaises(bot.TaggingError):
                bot.validate_commit8(bad)

        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "bot_state.json"
            s1 = bot.PersistedState.load(state_path, "abcdef12")
            t0 = 1_767_000_000.2
            id1 = s1.next_client_order_id(now_ts=t0, state_file=state_path)
            id2 = s1.next_client_order_id(now_ts=t0, state_file=state_path)
            s1.peak_pnl_pct["BTC-PERP.HYPERLIQUID"] = 0.0085
            s1.last_add_at["BTC-PERP.HYPERLIQUID"] = t0
            s1.save(state_path, now_ts=t0)
            s2 = bot.PersistedState.load(state_path, "abcdef12")
            id3 = s2.next_client_order_id(now_ts=t0, state_file=state_path)
            id4 = s2.next_client_order_id(now_ts=t0 + 50.0, state_file=state_path)
            self.assertTrue(all(bot.is_valid_order_tag(x) for x in (id1, id2, id3, id4)))
            seqs = [int(x.rsplit(".", 1)[1]) for x in (id1, id2, id3, id4)]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(set(seqs)), 4)
            self.assertAlmostEqual(s2.peak_pnl_pct["BTC-PERP.HYPERLIQUID"], 0.0085, places=9)
            self.assertAlmostEqual(s2.last_add_at["BTC-PERP.HYPERLIQUID"], t0, places=6)


class TestPositionsSpecsAndCandles(unittest.TestCase):
    def test_signed_positions_and_avg_cost_priority(self) -> None:
        positions = bot.parse_positions(
            {
                "items": [
                    {"symbol": "BTC-PERP.HYPERLIQUID", "qty": "-0.005", "avg_cost": "95100.5", "avg_entry_price": "99999"},
                    {"symbol": "ETH-PERP.HYPERLIQUID", "qty": -1e-4, "avg_entry_price": "3400.0"},
                    {"symbol": "SOL-PERP.HYPERLIQUID", "qty": "NaN", "avg_cost": "190"},
                    {"symbol": "XRP-PERP.HYPERLIQUID", "qty": "-0.0", "avg_cost": "2.4"},
                ]
            },
            {},
        )
        btc = positions["BTC-PERP.HYPERLIQUID"]
        self.assertAlmostEqual(btc.qty, -0.005, places=9)
        self.assertEqual(btc.qty_text, "-0.005")
        self.assertEqual(btc.abs_qty_text, "0.005")
        self.assertAlmostEqual(btc.entry_price or 0.0, 95100.5, places=6)

        eth = positions["ETH-PERP.HYPERLIQUID"]
        self.assertAlmostEqual(eth.qty, -0.0001, places=9)
        self.assertEqual(eth.qty_text, "-0.0001")
        self.assertEqual(eth.abs_qty_text, "0.0001")

        self.assertNotIn("SOL-PERP.HYPERLIQUID", positions)
        self.assertEqual(positions["XRP-PERP.HYPERLIQUID"].qty, 0.0)
        self.assertEqual(positions["XRP-PERP.HYPERLIQUID"].abs_qty_text, "0")

    def test_format_qty_for_instrument_decimal_floor_and_min(self) -> None:
        self.assertEqual(bot.format_qty_for_instrument(0.0012399, "0.00001", "0.00001"), "0.00123")
        self.assertEqual(bot.format_qty_for_instrument("0.000009", "0.00001", "0.00001"), "0")
        self.assertEqual(bot.format_qty_for_instrument(12.99, "1", "1"), "12")
        self.assertEqual(bot.format_qty_for_instrument(0.99, "1", "1"), "0")
        self.assertEqual(bot.format_qty_for_instrument(4.37, "0.1", "0.1"), "4.3")
        self.assertEqual(bot.format_qty_for_instrument(0.005, "0.01", "0.01"), "0")
        self.assertEqual(bot.format_qty_for_instrument(float("nan"), "0.01", "0.01"), "0")
        self.assertEqual(bot.format_qty_for_instrument(-1.0, "0.01", "0.01"), "0")

    def test_build_order_request_perp_open_close_without_notional(self) -> None:
        open_long = bot.build_order_request(
            "BTC-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.1", qty_text="0.00420", position_effect="open"
        )
        self.assertEqual(open_long["qty"], "0.00420")
        self.assertEqual(open_long["position_effect"], "open")
        self.assertNotIn("notional", open_long)

        close_short = bot.build_order_request(
            "ETH-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.2", qty_text="0.1250", position_effect="close"
        )
        self.assertEqual(close_short["side"], "buy")
        self.assertEqual(close_short["position_effect"], "close")
        self.assertEqual(close_short["qty"], "0.1250")
        self.assertNotIn("notional", close_short)

        open_short = bot.build_order_request(
            "SOL-PERP.HYPERLIQUID", "sell", "mf1.deadbeef.3", qty_text="2.50", position_effect="open"
        )
        self.assertEqual(open_short["side"], "sell")
        self.assertEqual(open_short["position_effect"], "open")
        self.assertNotIn("notional", open_short)

        with self.assertRaises(ValueError):
            bot.build_order_request("BTC-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.4", notional_usd=500.0)
        with self.assertRaises(ValueError):
            bot.build_order_request("BTC-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.5", qty_text="0.01", position_effect="flip")

    def test_5m_bar_bucket_update_vs_append(self) -> None:
        cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",))
        runtime = bot.BotRuntime(cfg=cfg, api_key="", persisted=bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0))
        t0 = 1_767_000_000.0  # multiple of 300? compute exact bucket start
        t0 = float(int(t0 // 300) * 300)
        q1 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 95000.0, 94995.0, 95005.0, t0, 1e8, "hl", 0.00005)
        q2 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 95050.0, 95045.0, 95055.0, t0 + 20.0, 1e8, "hl", 0.00005)
        q3 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 95120.0, 95115.0, 95125.0, t0 + 300.0, 1e8, "hl", 0.00005)

        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q1}, t0)
        self.assertEqual(list(runtime.history["BTC-PERP.HYPERLIQUID"]), [95000.0])
        # Same 5m bucket updates last bar in-place.
        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q2}, t0 + 20.0)
        self.assertEqual(list(runtime.history["BTC-PERP.HYPERLIQUID"]), [95050.0])
        # Next 5m bucket appends a new bar.
        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q3}, t0 + 300.0)
        self.assertEqual(list(runtime.history["BTC-PERP.HYPERLIQUID"]), [95050.0, 95120.0])
        # Transient gap < 1h must NOT wipe history.
        q4 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 95200.0, 95195.0, 95205.0, t0 + 1800.0, 1e8, "hl", 0.00005)
        bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q4}, t0 + 1800.0)
        self.assertEqual(len(runtime.history["BTC-PERP.HYPERLIQUID"]), 3)

    def test_hyperliquid_candle_and_quote_fetch_parsers(self) -> None:
        def fake_fetch(url: str, payload: dict[str, object] | None = None) -> object:
            self.assertEqual(url, bot.HYPERLIQUID_INFO_URL)
            assert payload is not None
            if payload["type"] == "candleSnapshot":
                return [
                    {"t": 2000, "c": "95100.5"},
                    {"t": 1000, "c": "95000.0"},
                    {"t": 3000, "c": "bad"},
                ]
            if payload["type"] == "metaAndAssetCtxs":
                return [
                    {"universe": [{"name": "BTC"}]},
                    [{"dayNtlVlm": "1200000000", "funding": "0.00005", "midPx": "95050.0"}],
                ]
            if payload["type"] == "l2Book":
                return {"levels": [[{"px": "95040.0"}], [{"px": "95060.0"}]]}
            raise AssertionError(f"Unexpected payload: {payload}")

        closes = bot.fetch_hyperliquid_candles("BTC", "5m", 6, now_ts=1_767_000_000.0, fetch_fn=fake_fetch)
        self.assertEqual(closes, [95000.0, 95100.5])
        quotes = bot.fetch_hyperliquid_quotes(["BTC-PERP.HYPERLIQUID"], now_ts=1_767_000_000.0, fetch_fn=fake_fetch)
        q = quotes["BTC-PERP.HYPERLIQUID"]
        self.assertEqual(q.mid, 95050.0)
        self.assertEqual(q.funding_hourly, 0.00005)
        self.assertEqual(q.volume_24h_usd, 1_200_000_000.0)
        self.assertEqual(q.source, "hyperliquid")


class TestQuoteGuardsAndExposureCaps(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="1234abcd")
        self.now = 1_767_000_000.0

    def test_quote_filters_spread_staleness_liquidity_and_jump(self) -> None:
        good = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=100_000.0, bid=99_950.0, ask=100_050.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        self.assertEqual(bot.validate_quote(good, self.now, self.cfg, prev_price=99_500.0), (True, "ok"))

        wide = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=100_000.0, bid=99_900.0, ask=100_100.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(wide, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("spread_too_wide:"))

        stale = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=100_000.0, bid=99_990.0, ask=100_010.0, timestamp=self.now - 180.0, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(stale, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("stale_quote:"))

        future = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=100_000.0, bid=99_990.0, ask=100_010.0, timestamp=self.now + 120.0, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(future, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("future_quote:"))

        illiquid = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=100_000.0, bid=99_990.0, ask=100_010.0, timestamp=self.now, volume_24h_usd=2_000_000.0)
        ok, reason = bot.validate_quote(illiquid, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("insufficient_liquidity:"))

        jump = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=130_000.0, bid=129_990.0, ask=130_010.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(jump, self.now, self.cfg, prev_price=100_000.0)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("tick_jump_outlier:"))

        crossed = bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid=100_000.0, bid=100_050.0, ask=99_950.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        self.assertEqual(bot.validate_quote(crossed, self.now, self.cfg), (False, "invalid_price"))

    def test_sizing_and_signed_gross_exposure_hard_caps(self) -> None:
        cfg = bot.BotConfig(commit8="1234abcd", max_asset_frac=0.50, max_gross_exposure=0.90)
        self.assertEqual(cfg.max_asset_frac, 0.095)
        self.assertEqual(cfg.max_gross_exposure, 0.50)

        capped = bot.cap_gross_exposure(
            {
                "BTC-PERP.HYPERLIQUID": 0.20,
                "ETH-PERP.HYPERLIQUID": -0.20,
                "SOL-PERP.HYPERLIQUID": 0.20,
                "HYPE-PERP.HYPERLIQUID": -0.20,
                "ZEC-PERP.HYPERLIQUID": 0.20,
                "NEAR-PERP.HYPERLIQUID": -0.20,
            },
            max_asset_frac=0.095,
            max_gross_exposure=0.50,
        )
        self.assertTrue(all(abs(v) <= 0.095 + 1e-12 for v in capped.values()))
        self.assertAlmostEqual(sum(abs(v) for v in capped.values()), 0.50, places=9)
        self.assertLess(capped["ETH-PERP.HYPERLIQUID"], 0.0)


class TestSignalsRiskAndExecution(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="a1b2c3d4")
        self.now = float(int(1_767_000_000 // 300) * 300)

    def test_bidirectional_signals_funding_filter_and_no_direct_flip(self) -> None:
        uptrend = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
        downtrend = _make_trend_series(base=3400.0, bars=28, drift=-0.00055, amp=0.0004)

        d_long = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", uptrend, self.cfg, funding_hourly=0.00005)
        self.assertEqual(d_long.action, "enter_long")
        self.assertGreater(d_long.target_frac, 0.0)
        self.assertLessEqual(d_long.target_frac, 0.095)

        d_short = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", downtrend, self.cfg, funding_hourly=-0.00005)
        self.assertEqual(d_short.action, "enter_short")
        self.assertLess(d_short.target_frac, 0.0)
        self.assertGreaterEqual(d_short.target_frac, -0.095)

        # Spot symbol blocks shorts.
        d_spot_short = bot.evaluate_signal("ETH-USD", downtrend, self.cfg)
        self.assertEqual(d_spot_short.action, "hold_flat")
        self.assertEqual(d_spot_short.reason, "shorts_disabled")

        # Crowded funding blocks extreme-side entries.
        d_fund_long = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", uptrend, self.cfg, funding_hourly=0.0004)
        self.assertEqual(d_fund_long.action, "hold_flat")
        self.assertTrue(d_fund_long.reason.startswith("funding_crowded_long:"))

        d_fund_short = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", downtrend, self.cfg, funding_hourly=-0.0004)
        self.assertEqual(d_fund_short.action, "hold_flat")
        self.assertTrue(d_fund_short.reason.startswith("funding_crowded_short:"))

        # Holding long in a strong downtrend exits to flat (target_frac == 0.0), NEVER flips directly to short.
        long_pos = bot.PositionInfo(qty=0.01, qty_text="0.01", entry_price=downtrend[-1])
        d_no_flip = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", downtrend, self.cfg, position=long_pos)
        self.assertEqual(d_no_flip.action, "exit_long")
        self.assertEqual(d_no_flip.target_frac, 0.0)

        # Holding short in a strong uptrend exits to flat (target_frac == 0.0), NEVER flips directly to long.
        short_pos = bot.PositionInfo(qty=-0.01, qty_text="-0.01", entry_price=uptrend[-1])
        d_no_flip_s = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", uptrend, self.cfg, position=short_pos)
        self.assertEqual(d_no_flip_s.action, "exit_short")
        self.assertEqual(d_no_flip_s.target_frac, 0.0)

    def test_trailing_profit_lock_and_tight_stop_loss_long_and_short(self) -> None:
        # Long stop-loss at -1.4%.
        long_pos = bot.PositionInfo(qty=0.01, qty_text="0.01", entry_price=100_000.0)
        d_sl_l = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", [98_500.0] * 5, self.cfg, position=long_pos)
        self.assertEqual(d_sl_l.action, "exit_long")
        self.assertTrue(d_sl_l.reason.startswith("stop_loss:"))

        # Short stop-loss at -1.4% (price rises +1.5%).
        short_pos = bot.PositionInfo(qty=-1.0, qty_text="-1", entry_price=100.0)
        d_sl_s = bot.evaluate_signal("SOL-PERP.HYPERLIQUID", [101.5] * 5, self.cfg, position=short_pos)
        self.assertEqual(d_sl_s.action, "exit_short")
        self.assertTrue(d_sl_s.reason.startswith("stop_loss:"))

        # Long trailing profit lock: peaked at +1.0%, pulled back to +0.5% (<= max(0.0028, 0.010 - 0.0042) = 0.0058).
        d_trail_l = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", [100_500.0] * 5, self.cfg, position=long_pos, peak_pnl_pct=0.010
        )
        self.assertEqual(d_trail_l.action, "exit_long")
        self.assertTrue(d_trail_l.reason.startswith("trailing_profit_lock:"))

        # Short trailing profit lock: entry 100, price 99.5 (+0.5% PnL), peaked at +0.9% -> locks out <= 0.0048? Check +0.4% (99.6).
        d_trail_s = bot.evaluate_signal(
            "SOL-PERP.HYPERLIQUID", [99.6] * 5, self.cfg, position=short_pos, peak_pnl_pct=0.009
        )
        self.assertEqual(d_trail_s.action, "exit_short")
        self.assertTrue(d_trail_s.reason.startswith("trailing_profit_lock:"))

    def test_two_tranche_staged_entry_and_add_spacing(self) -> None:
        cfg = bot.BotConfig(commit8="a1b2c3d4", symbols=("BTC-PERP.HYPERLIQUID",), add_spacing_sec=60.0)
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        series = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
        runtime.history["BTC-PERP.HYPERLIQUID"] = deque(series[:-1], maxlen=128)
        runtime.priced_at["BTC-PERP.HYPERLIQUID"] = self.now - cfg.poll_sec
        runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((self.now - 300.0) // 300)
        q = bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, self.now, 1e9, "hl", 0.00005)

        plan1 = bot.plan_cycle(runtime, 10_000.0, 10_000.0, {}, {"BTC-PERP.HYPERLIQUID": q}, self.now, dry_run=True)
        self.assertEqual(len(plan1["planned_orders"]), 1)
        first_est = plan1["planned_orders"][0]["est_usd"]
        target_usd = abs(plan1["signals"][0]["target_frac"]) * 10_000.0
        # First tranche from flat is capped near 50% of full target.
        self.assertLessEqual(first_est, 0.50 * target_usd + 10.0)
        self.assertEqual(plan1["planned_orders"][0]["position_effect"], "open")

        # Holding tranche 1 within add_spacing_sec (20s < 60s) must NOT add yet.
        qty1 = float(plan1["planned_orders"][0]["qty_text"])
        pos1 = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=qty1, qty_text=plan1["planned_orders"][0]["qty_text"], entry_price=series[-1])}
        persisted.last_add_at["BTC-PERP.HYPERLIQUID"] = self.now
        q2 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, self.now + 20.0, 1e9, "hl", 0.00005)
        plan2 = bot.plan_cycle(runtime, 10_000.0, 10_000.0, pos1, {"BTC-PERP.HYPERLIQUID": q2}, self.now + 20.0)
        self.assertEqual(plan2["planned_orders"], [])

        # Once add_spacing_sec (60s) passes, tranche 2 adds cleanly.
        q3 = bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, self.now + 65.0, 1e9, "hl", 0.00005)
        plan3 = bot.plan_cycle(runtime, 10_000.0, 10_000.0, pos1, {"BTC-PERP.HYPERLIQUID": q3}, self.now + 65.0)
        self.assertEqual(len(plan3["planned_orders"]), 1)
        self.assertEqual(plan3["planned_orders"][0]["position_effect"], "open")

    def test_drawdown_throttle_and_circuit_breaker_flattens_longs_and_shorts(self) -> None:
        persisted = bot.PersistedState(commit8="a1b2c3d4", peak_equity=10_000.0)
        dd_ok = bot.update_drawdown_state(persisted, 9_850.0, self.cfg, self.now)
        self.assertEqual(dd_ok["sizing_scale"], 1.0)
        self.assertFalse(dd_ok["circuit_breaker_halted"])

        dd_throttle = bot.update_drawdown_state(persisted, 9_800.0, self.cfg, self.now)
        self.assertEqual(dd_throttle["sizing_scale"], 0.5)
        self.assertFalse(dd_throttle["circuit_breaker_halted"])

        dd_halt = bot.update_drawdown_state(persisted, 9_640.0, self.cfg, self.now)
        self.assertEqual(dd_halt["sizing_scale"], 0.0)
        self.assertTrue(dd_halt["circuit_breaker_halted"])

        long_pos = bot.PositionInfo(qty=0.008, qty_text="0.008", entry_price=95000.0)
        short_pos = bot.PositionInfo(qty=-0.2, qty_text="-0.2", entry_price=3400.0)
        d_halt_l = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", [94000.0] * 3, self.cfg, position=long_pos, circuit_breaker_halted=True)
        d_halt_s = bot.evaluate_signal("ETH-PERP.HYPERLIQUID", [3450.0] * 3, self.cfg, position=short_pos, circuit_breaker_halted=True)
        self.assertEqual(d_halt_l.action, "exit_long")
        self.assertEqual(d_halt_s.action, "exit_short")
        self.assertEqual(d_halt_l.reason, "circuit_breaker_halt")
        self.assertEqual(d_halt_s.reason, "circuit_breaker_halt")

    def test_run_step_zero_warmup_seeding_and_perp_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            runtime = bot.BotRuntime(cfg=cfg, api_key="test-key-not-real", persisted=persisted)
            series = _make_trend_series(base=95000.0, bars=40, drift=0.00055, amp=0.0004)
            sent_orders: list[dict[str, object]] = []

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty_increment": "0.00001", "min_qty": "0.00001"}]}
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "10000.00"}
                if path == "/v1/positions":
                    return {"items": []}
                if path == "/v1/orders" and payload is not None:
                    sent_orders.append(payload)
                    return {"order": {"id": "ord_123", "status": "filled", "filled_qty": payload["qty"]}, "receipt": {"order_id": "ord_123"}}
                raise AssertionError(f"Unexpected path: {path}")

            def fake_candles(coin: str, interval: str = "5m", hours: int = 6, now_ts: float | None = None) -> list[float]:
                return list(series)

            def fake_quotes(symbols: object, now_ts: float | None = None) -> dict[str, bot.MarketQuote]:
                p = series[-1]
                return {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", p, p * 0.9999, p * 1.0001, self.now, 1e9, "hyperliquid", 0.00005)}

            res = bot.run_step(runtime, now_ts=self.now, api_fn=fake_api, public_quote_fn=fake_quotes, hl_candle_fn=fake_candles)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["seeded_count"], 1)
            self.assertEqual(len(sent_orders), 1)
            order = sent_orders[0]
            self.assertEqual(order["asset_class"], "crypto")
            self.assertEqual(order["symbol"], "BTC-PERP.HYPERLIQUID")
            self.assertEqual(order["side"], "buy")
            self.assertEqual(order["position_effect"], "open")
            self.assertIn("qty", order)
            self.assertNotIn("notional", order)
            self.assertTrue(bot.is_valid_order_tag(str(order["client_order_id"])))
            self.assertEqual(runtime.persisted.window_fills_seen, 1)
            self.assertEqual(runtime.persisted.tagged_share, 1.0)
            self.assertTrue(state_path.exists())

    def test_fill_pacing_statuses(self) -> None:
        start = bot.RACE_START_TS
        end = bot.RACE_END_TS
        mid = start + 0.5 * (end - start)
        self.assertEqual(bot.evaluate_fill_pacing(0, start - 3600.0)["status"], "before_window")
        self.assertEqual(bot.evaluate_fill_pacing(10, mid)["status"], "met")
        self.assertEqual(bot.evaluate_fill_pacing(6, mid)["status"], "on_pace")
        self.assertEqual(bot.evaluate_fill_pacing(1, mid)["status"], "behind_pace")
        self.assertEqual(bot.evaluate_fill_pacing(9, end + 60.0)["status"], "after_window_missed")


class TestCLIAndSandboxEntrypoint(unittest.TestCase):
    def test_dry_run_cli_offline_without_secrets(self) -> None:
        env = dict(os.environ)
        env.pop("CT_API_KEY", None)
        env.pop("RACE_COMMIT8", None)
        env.pop("ALLOW_PERPS", None)
        proc = subprocess.run(
            [sys.executable, str(BOT_PYTHON_DIR / "main.py"), "--dry-run"],
            cwd=str(BOT_PYTHON_DIR),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        doc = json.loads(proc.stdout)
        self.assertEqual(doc["mode"], "dry_run")
        self.assertEqual(doc["asset_class"], "crypto")
        self.assertEqual(doc["network_mutations"], 0)
        self.assertTrue(doc["allow_perps"])
        self.assertTrue(doc["allow_perps_false_refuses_perps"])
        self.assertLessEqual(doc["max_asset_frac"], 0.095)
        self.assertLessEqual(doc["max_gross_exposure"], 0.50)
        self.assertLessEqual(doc["gross_target_exposure"], 0.50)
        self.assertTrue(doc["tagging"]["valid_format_all"])
        self.assertEqual(doc["tagging"]["tagged_share"], 1.0)
        actions = {s["action"] for s in doc["signals"]}
        self.assertIn("enter_long", actions)
        self.assertIn("enter_short", actions)
        effects = {item["order"].get("position_effect") for item in doc["planned_orders"]}
        self.assertIn("open", effects)
        self.assertIn("close", effects)
        for item in doc["planned_orders"]:
            order = item["order"]
            self.assertEqual(order["asset_class"], "crypto")
            self.assertIn("qty", order)
            self.assertNotIn("notional", order)
            self.assertTrue(bot.is_valid_order_tag(order["client_order_id"]))

    def test_dry_run_rejects_only_non_crypto_symbols(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BOT_PYTHON_DIR / "main.py"), "--dry-run", "--symbols", "AAPL,EUR-USD"],
            cwd=str(BOT_PYTHON_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_sandbox_entrypoint_byte_identical_copy(self) -> None:
        src_predicted = (BOT_ROOT_DIR / "PREDICTED.json").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            out1 = Path(tmp) / "out1"
            out2 = Path(tmp) / "out2"
            flags = ["-P", "-s"] if sys.version_info >= (3, 11) else ["-s"]
            for out_dir in (out1, out2):
                env = dict(os.environ)
                env["MAKEFUN_BOT_DIR"] = str(BOT_ROOT_DIR)
                env["MAKEFUN_OUTPUT_DIR"] = str(out_dir)
                proc = subprocess.run(
                    [sys.executable, *flags, str(BOT_ROOT_DIR / "main.py")],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            b1 = (out1 / "PREDICTED.json").read_bytes()
            b2 = (out2 / "PREDICTED.json").read_bytes()
            self.assertEqual(b1, src_predicted)
            self.assertEqual(b2, src_predicted)
            self.assertEqual(b1, b2)

    def test_main_in_process_dry_run_helper(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bot.main(["--dry-run", "--equity", "25000", "--window-fills", "4"])
        self.assertEqual(rc, 0)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["equity_usd"], 25000.0)
        self.assertEqual(doc["fill_pacing"]["window_fills"], 4)


class _FakeHTTPResponse:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


def _http_error(url: str, code: int, body: bytes = b'{"error":"err"}', retry_after: str | None = None) -> HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return HTTPError(url, code, f"HTTP {code}", headers, io.BytesIO(body))


class TestLiveRaceRegressionGuards(unittest.TestCase):
    def test_decimal_formatting_and_no_scientific_notation(self) -> None:
        self.assertEqual(bot.normalize_decimal_str("1e-5"), "0.00001")
        self.assertEqual(bot.normalize_decimal_str(1e-6), "0.000001")
        self.assertEqual(bot.normalize_decimal_str("0.001000"), "0.001000")
        for bad in ("NaN", "Inf", "-0.5", "abc", "", None, True):
            self.assertEqual(bot.normalize_decimal_str(bad), "0")

        buy_req = bot.build_order_request("BTC-USD", "buy", "mf1.deadbeef.1", notional_usd=100.009)
        self.assertEqual(buy_req["notional"], "100.00")
        with self.assertRaises(ValueError):
            bot.build_order_request("BTC-USD", "buy", "mf1.deadbeef.1", notional_usd=0.004)

        sell_req = bot.build_order_request("BTC-USD", "sell", "mf1.deadbeef.2", qty_text="1e-5")
        self.assertEqual(sell_req["qty"], "0.00001")
        self.assertNotIn("e", sell_req["qty"].lower())

    def test_extract_cash_available_zero_negative_and_nan(self) -> None:
        self.assertEqual(bot.extract_cash_available({"buying_power": "0", "cash": "500"}, 10_000.0), 0.0)
        self.assertEqual(bot.extract_cash_available({"buying_power": "-12.50", "cash": "500"}, 10_000.0), 0.0)
        self.assertEqual(bot.extract_cash_available({"buying_power": "NaN", "cash": "500"}, 10_000.0), 0.0)
        self.assertEqual(bot.extract_cash_available({"cash": "250.50"}, 10_000.0), 250.50)

    def test_mppm_sizing_nan_inf_and_underflow_guards(self) -> None:
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, 1e-320, gamma=1e-10), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(float("nan"), 0.01, gamma=10.0), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, float("inf"), gamma=10.0), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, 0.01, gamma=float("nan")), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.01, 0.01, gamma=10.0, shrinkage=float("inf")), 0.0)
        with self.assertRaises(ValueError):
            bot.BotConfig(commit8="1234abcd", gamma=float("nan"))
        with self.assertRaises(ValueError):
            bot.BotConfig(commit8="1234abcd", max_asset_frac=float("nan"))

    def test_plan_cycle_respects_unquoted_short_exposure_and_zero_bp(self) -> None:
        now = float(int(1_767_000_000 // 300) * 300)
        cfg = bot.BotConfig(
            commit8="cafe0123",
            symbols=("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID"),
            max_asset_frac=0.095,
            max_gross_exposure=0.10,
        )
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        series = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
        runtime.history["BTC-PERP.HYPERLIQUID"] = deque(series[:-1], maxlen=128)
        runtime.priced_at["BTC-PERP.HYPERLIQUID"] = now - cfg.poll_sec
        runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((now - 300.0) // 300)
        quotes = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, now, 1e9, "hl")}
        # Unquoted short worth $900 = 9% of $10k leaves only 1% room under 10% gross cap.
        positions = {"ETH-PERP.HYPERLIQUID": bot.PositionInfo(qty=-0.25, qty_text="-0.25", entry_price=3600.0)}
        plan = bot.plan_cycle(runtime, 10_000.0, 10_000.0, positions, quotes, now)
        self.assertLessEqual(plan["gross_target_exposure"], 0.01 + 1e-6)
        zero_bp_plan = bot.plan_cycle(runtime, 10_000.0, 0.0, {}, quotes, now)
        self.assertEqual(zero_bp_plan["planned_orders"], [])

    def test_closing_perp_short_does_not_inflate_remaining_cash(self) -> None:
        now = float(int(1_767_000_000 // 300) * 300)
        cfg = bot.BotConfig(
            commit8="cafe0123",
            symbols=("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID"),
        )
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        up = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
        runtime.history["BTC-PERP.HYPERLIQUID"] = deque(up[:-1], maxlen=128)
        runtime.history["ETH-PERP.HYPERLIQUID"] = deque(_make_trend_series(base=3400.0, bars=27, drift=0.0005, amp=0.0003), maxlen=128)
        runtime.last_bar_bucket["BTC-PERP.HYPERLIQUID"] = int((now - 300.0) // 300)
        runtime.last_bar_bucket["ETH-PERP.HYPERLIQUID"] = int((now - 300.0) // 300)
        quotes = {
            "BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", up[-1], up[-1] * 0.9999, up[-1] * 1.0001, now, 1e9, "hl"),
            "ETH-PERP.HYPERLIQUID": bot.MarketQuote("ETH-PERP.HYPERLIQUID", 3450.0, 3449.5, 3450.5, now, 1e9, "hl"),
        }
        # Zero cash available: short close must still execute, while new BTC long must NOT open off phantom freed cash.
        positions = {"ETH-PERP.HYPERLIQUID": bot.PositionInfo(qty=-0.25, qty_text="-0.25", entry_price=3400.0)}
        plan = bot.plan_cycle(runtime, 10_000.0, 0.0, positions, quotes, now)
        self.assertEqual(len(plan["planned_orders"]), 1)
        self.assertEqual(plan["planned_orders"][0]["symbol"], "ETH-PERP.HYPERLIQUID")
        self.assertEqual(plan["planned_orders"][0]["position_effect"], "close")

    def test_run_step_clears_stale_state_for_external_flat_symbol(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("DOGE-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            persisted.entry_prices["DOGE-PERP.HYPERLIQUID"] = 0.35
            persisted.peak_pnl_pct["DOGE-PERP.HYPERLIQUID"] = 0.012
            persisted.last_add_at["DOGE-PERP.HYPERLIQUID"] = 1_766_999_900.0
            runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            flat_series = [0.34] * 30

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": []}
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "10000.00"}
                if path == "/v1/positions":
                    return {"items": []}
                raise AssertionError(f"Unexpected path: {path}")

            def fake_quotes(symbols: object, now_ts: float | None = None) -> dict[str, bot.MarketQuote]:
                return {"DOGE-PERP.HYPERLIQUID": bot.MarketQuote("DOGE-PERP.HYPERLIQUID", 0.34, 0.3399, 0.3401, 1_767_000_000.0, 1e8, "hl")}

            bot.run_step(
                runtime,
                now_ts=1_767_000_000.0,
                api_fn=fake_api,
                public_quote_fn=fake_quotes,
                hl_candle_fn=lambda *a, **kw: list(flat_series),
            )
            self.assertNotIn("DOGE-PERP.HYPERLIQUID", runtime.persisted.entry_prices)
            self.assertNotIn("DOGE-PERP.HYPERLIQUID", runtime.persisted.peak_pnl_pct)
            self.assertNotIn("DOGE-PERP.HYPERLIQUID", runtime.persisted.last_add_at)

    def test_api_json_user_agent_and_429_5xx_retry_policy(self) -> None:
        seen_ua: list[str] = []
        sleeps: list[float] = []
        calls = 0

        def fake_get_urlopen(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal calls
            calls += 1
            seen_ua.append(req.get_header("User-agent"))  # type: ignore[attr-defined]
            if calls == 1:
                raise _http_error("https://api.predicted.gg/v1/account", 429, retry_after="0.25")
            if calls == 2:
                raise _http_error("https://api.predicted.gg/v1/account", 503)
            return _FakeHTTPResponse(b'{"equity":"10000"}')

        with patch.object(bot, "urlopen", side_effect=fake_get_urlopen):
            res = bot.api_json("https://api.predicted.gg", "k", "/v1/account", sleep_fn=sleeps.append)
        self.assertEqual(res["equity"], "10000")
        self.assertEqual(calls, 3)
        self.assertEqual(sleeps, [0.25, 1.0])
        self.assertTrue(all(ua == bot.USER_AGENT for ua in seen_ua))

        post_calls = 0

        def fake_post_429(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal post_calls
            post_calls += 1
            if post_calls == 1:
                raise _http_error("https://api.predicted.gg/v1/orders", 429, retry_after="0")
            return _FakeHTTPResponse(b'{"order":{"id":"ord_1"}}')

        with patch.object(bot, "urlopen", side_effect=fake_post_429):
            res2 = bot.api_json("https://api.predicted.gg", "k", "/v1/orders", {"symbol": "BTC-PERP.HYPERLIQUID"}, sleep_fn=lambda _: None)
        self.assertEqual(res2["order"]["id"], "ord_1")
        self.assertEqual(post_calls, 2)

        post_503_calls = 0

        def fake_post_503(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal post_503_calls
            post_503_calls += 1
            raise _http_error("https://api.predicted.gg/v1/orders", 503)

        with patch.object(bot, "urlopen", side_effect=fake_post_503):
            with self.assertRaises(RuntimeError):
                bot.api_json("https://api.predicted.gg", "k", "/v1/orders", {"symbol": "BTC-PERP.HYPERLIQUID"}, sleep_fn=lambda _: None)
        self.assertEqual(post_503_calls, 1)

        fq_calls = 0

        def fake_fetch(req: object, timeout: int = 15) -> _FakeHTTPResponse:
            nonlocal fq_calls
            fq_calls += 1
            if fq_calls == 1:
                raise _http_error(bot.HYPERLIQUID_INFO_URL, 429, retry_after="0")
            return _FakeHTTPResponse(b'[{"t":1000,"c":"95000"}]')

        with patch.object(bot, "urlopen", side_effect=fake_fetch):
            doc = bot.fetch_json(bot.HYPERLIQUID_INFO_URL, {"type": "candleSnapshot"}, sleep_fn=lambda _: None)
        self.assertIsInstance(doc, list)
        self.assertEqual(fq_calls, 2)


if __name__ == "__main__":
    unittest.main()
