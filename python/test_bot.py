"""Offline unit test suite for predicted-crypto-week-02 v4 (C10_mr4h_0.36x_tr20) bot."""

from __future__ import annotations

from collections import deque
from contextlib import redirect_stdout
from email.message import Message
import io
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

BOT_PYTHON_DIR = Path(__file__).resolve().parent
BOT_ROOT_DIR = BOT_PYTHON_DIR.parent
if str(BOT_PYTHON_DIR) not in sys.path:
    sys.path.insert(0, str(BOT_PYTHON_DIR))

import main as bot  # noqa: E402


def _make_mr_bars(p0: float = 100.0, direction: str = "long", step_4h: float = 0.012, bounce_1h: float = 0.005) -> list[float]:
    bars = [p0 * math.exp(0.0004 * math.sin(i * 1.1)) for i in range(21)]
    anchor = bars[-1]
    if direction == "long":
        bars.extend([anchor * (1.0 - step_4h), anchor * (1.0 - 2.0 * step_4h), anchor * (1.0 - 3.0 * step_4h)])
        bars.append(bars[-1] * (1.0 + bounce_1h))
    elif direction == "short":
        bars.extend([anchor * (1.0 + step_4h), anchor * (1.0 + 2.0 * step_4h), anchor * (1.0 + 3.0 * step_4h)])
        bars.append(bars[-1] * (1.0 - bounce_1h))
    else:
        bars.extend([anchor * (1.0 + 0.0003 * math.cos(i)) for i in range(4)])
    return bars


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
        score_steady = bot.compute_mppm(steady, gamma=10.0)
        score_vol = bot.compute_mppm(volatile, gamma=10.0)
        self.assertGreater(score_steady, 0.0)
        self.assertGreater(score_steady, score_vol)
        self.assertLess(score_vol, bot.compute_mppm(volatile, gamma=3.0))

    def test_mppm_liquidation_and_ruin_floors(self) -> None:
        self.assertEqual(bot.compute_mppm([0.02, 0.02], liquidations=1), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, -1.0]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, 0.01], close_equities=[100.0, 0.0]), -100.0)
        self.assertEqual(bot.compute_mppm([0.01, 0.01], close_equities=[100.0, -5.0]), -100.0)

    def test_mppm_length_mismatch_raises(self) -> None:
        with self.assertRaises(ValueError):
            bot.compute_mppm([0.01, 0.02], rf_returns=[0.0])

    def test_max_drawdown_computation(self) -> None:
        self.assertEqual(bot.compute_max_drawdown([100.0, 105.0, 110.0]), 0.0)
        self.assertAlmostEqual(bot.compute_max_drawdown([100.0, 120.0, 108.0, 114.0]), 0.10, places=9)
        self.assertEqual(bot.compute_max_drawdown([100.0, 0.0, 50.0]), 1.0)


class TestUniverseGuardsTaggingAndSignals(unittest.TestCase):
    def test_sighup_handler_installed_if_supported(self) -> None:
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("SIGHUP not available on platform")
        prev = signal.getsignal(signal.SIGHUP)
        try:
            bot.install_signal_handlers()
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, prev)

    def test_10_coin_universe_defaults_and_specs(self) -> None:
        self.assertEqual(len(bot.UNIVERSE), 10)
        self.assertEqual(bot.UNIVERSE, bot.DEFAULT_SYMBOLS)
        self.assertIn("ADA-PERP.HYPERLIQUID", bot.UNIVERSE)
        self.assertIn("UNI-PERP.HYPERLIQUID", bot.UNIVERSE)
        self.assertEqual(bot.PERP_SPEC_DEFAULTS["ADA"], ("1", "1"))
        self.assertEqual(bot.PERP_SPEC_DEFAULTS["UNI"], ("0.1", "0.1"))
        for sym in bot.UNIVERSE:
            spec = bot.get_instrument_spec(sym, {})
            self.assertIsNotNone(spec, f"Missing fallback spec for {sym}")
            self.assertTrue(bot.is_allowed_crypto_symbol(sym, allow_perps=True))

    def test_dynamic_instrument_specs_override_fallback(self) -> None:
        def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
            self.assertIn("/v1/instruments", path)
            return {
                "items": [
                    {"symbol": "ADA-PERP.HYPERLIQUID", "qty_increment": "10", "min_qty": "10"},
                    {"symbol": "UNI-PERP.HYPERLIQUID", "qty_increment": "0.5", "min_qty": "1"},
                ]
            }

        specs = bot.fetch_instrument_specs("https://api.predicted.gg", "k", bot.UNIVERSE, api_fn=fake_api)
        self.assertEqual(specs["ADA-PERP.HYPERLIQUID"].qty_increment, "10")
        self.assertEqual(specs["UNI-PERP.HYPERLIQUID"].min_qty, "1")
        # Other coins keep exact fallback metadata.
        self.assertEqual(specs["BTC-PERP.HYPERLIQUID"].qty_increment, "0.00001")

    def test_allow_perps_env_default_true_vs_explicit_false(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            cfg, rejected = bot.load_config(bot.parse_args(["--dry-run"]))
            self.assertTrue(cfg.allow_perps)
            self.assertEqual(cfg.symbols, bot.UNIVERSE)
            self.assertEqual(rejected, [])
            self.assertEqual(cfg.poll_sec, 30)
            self.assertEqual(cfg.bar_sec, 3600)
            self.assertEqual(cfg.max_asset_frac, 0.36)
            self.assertEqual(cfg.max_single_order_frac, 0.24)
            self.assertEqual(cfg.max_gross_exposure, 1.08)
            self.assertEqual(cfg.max_concurrent_positions, 3)
            self.assertEqual(cfg.min_hold_sec, 7200.0)
            self.assertEqual(cfg.max_hold_sec, 64800.0)
            self.assertEqual(cfg.mr_entry_z, 1.60)
        for truthy in ("1", "true", "TRUE", "yes", "Yes"):
            self.assertTrue(bot.parse_bool_env("ALLOW_PERPS", default=False, raw=truthy))
        for falsy in ("0", "false", "FALSE", "no", "No"):
            self.assertFalse(bot.parse_bool_env("ALLOW_PERPS", default=True, raw=falsy))
        with self.assertRaises(ValueError):
            bot.parse_bool_env("ALLOW_PERPS", default=True, raw="maybe")
        with patch.dict(os.environ, {"ALLOW_PERPS": "0"}, clear=True):
            with self.assertRaises(bot.CryptoGuardError):
                bot.load_config(bot.parse_args(["--dry-run"]))

    def test_mf1_bind_order_protection_and_race_tag_format(self) -> None:
        self.assertTrue(bot.is_protected_bind_order("mf1:oua53rztmdar5hxdqkcachk7qhvc64yrydldqdhn"))
        self.assertFalse(bot.is_protected_bind_order("mf1.deadbeef.12345"))
        with self.assertRaises(bot.TaggingError):
            bot.assert_not_bind_order("mf1:oua53rztmdar5hxdqkcachk7qhvc64yrydldqdhn")
        # Non-bind tag passes safely.
        bot.assert_not_bind_order("mf1.deadbeef.12345")

    def test_symbol_allowlist_and_symbol_base(self) -> None:
        self.assertEqual(bot.symbol_base("ADA-PERP.HYPERLIQUID"), "ADA")
        self.assertEqual(bot.symbol_base("BTC-USD"), "BTC")
        self.assertEqual(bot.symbol_base("AAPL"), "")
        self.assertFalse(bot.is_allowed_crypto_symbol("BTC-PERP.HYPERLIQUID", allow_perps=False))
        for bad in ("AAPL", "NVDA", "SPY", "EUR-USD", "XAU-USD", "USDT-USD", "TSLA-PERP.HYPERLIQUID"):
            self.assertFalse(bot.is_allowed_crypto_symbol(bad, allow_perps=True))

    def test_filter_crypto_universe_dedupes_and_rejects(self) -> None:
        accepted, rejected = bot.filter_crypto_universe(
            ["BTC-USD", "AAPL", "BTC-USD", "EUR-USD", "ETH-USD", "SOL-PERP.HYPERLIQUID"],
            allow_perps=False,
        )
        self.assertEqual(accepted, ("BTC-USD", "ETH-USD"))
        self.assertEqual(rejected, ["AAPL", "EUR-USD", "SOL-PERP.HYPERLIQUID"])

    def test_assert_crypto_order_refuses_out_of_class_and_bad_tag(self) -> None:
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order({"asset_class": "equity", "symbol": "BTC-PERP.HYPERLIQUID", "client_order_id": "mf1.deadbeef.1"})
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order({"asset_class": "crypto", "symbol": "EUR-USD", "client_order_id": "mf1.deadbeef.1"})
        with self.assertRaises(bot.TaggingError):
            bot.assert_crypto_order({"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "client_order_id": "bad-id"})
        bot.assert_crypto_order({"asset_class": "crypto", "symbol": "BTC-PERP.HYPERLIQUID", "client_order_id": "mf1.deadbeef.42"})

    def test_commit8_validation_and_pre_order_monotonic_counter(self) -> None:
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
            s2 = bot.PersistedState.load(state_path, "abcdef12")
            id3 = s2.next_client_order_id(now_ts=t0, state_file=state_path)
            id4 = s2.next_client_order_id(now_ts=t0 + 50.0, state_file=state_path)
            seqs = [int(x.rsplit(".", 1)[1]) for x in (id1, id2, id3, id4)]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(set(seqs)), 4)


class TestClosed1hCandlesAndMr4hSignal(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="a1b2c3d4")
        self.now = bot.parse_iso_ts("2026-12-29T10:15:00Z")

    def test_hyperliquid_1h_candles_drop_open_trailing_bar(self) -> None:
        open_hour_ms = (int(self.now * 1000) // 3_600_000) * 3_600_000
        seen_payload: dict[str, object] = {}

        def fake_fetch(url: str, payload: dict[str, object] | None = None) -> object:
            assert payload is not None
            seen_payload.update(payload)
            return [
                {"t": open_hour_ms - 3_600_000, "c": "101.0"},
                {"t": open_hour_ms - 7_200_000, "c": "100.0"},
                {"t": open_hour_ms, "c": "999.0"},  # open candle MUST be dropped
                {"t": open_hour_ms + 3_600_000, "c": "888.0"},  # future candle dropped
            ]

        closes = bot.fetch_hyperliquid_candles("BTC", "1h", 32, now_ts=self.now, fetch_fn=fake_fetch)
        self.assertEqual(closes, [100.0, 101.0])
        req = seen_payload["req"]
        assert isinstance(req, dict)
        self.assertEqual(req["interval"], "1h")
        self.assertEqual(req["endTime"] - req["startTime"], 32 * 3_600_000)

    def test_mr4h_turn_formula_long_short_and_turn_intact(self) -> None:
        long_bars = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
        f_long = bot.compute_mr4h_signal(long_bars, live_mid=long_bars[-1] * 1.001)
        self.assertTrue(f_long["ready"])
        self.assertLessEqual(f_long["zf"], -1.60)
        self.assertGreater(f_long["r1"], 0.0)
        self.assertTrue(f_long["turn_intact"])
        self.assertAlmostEqual(f_long["mr_score"], -f_long["zf"], places=12)
        self.assertGreater(f_long["mr_score"], 0.0)

        # If live_mid slips below c[-2], turn_intact fails and mr_score becomes 0.0!
        f_broken = bot.compute_mr4h_signal(long_bars, live_mid=long_bars[-2] * 0.998)
        self.assertFalse(f_broken["turn_intact"])
        self.assertEqual(f_broken["mr_score"], 0.0)

        short_bars = _make_mr_bars(100.0, "short", step_4h=0.012, bounce_1h=0.005)
        f_short = bot.compute_mr4h_signal(short_bars, live_mid=short_bars[-1] * 0.999)
        self.assertGreaterEqual(f_short["zf"], 1.60)
        self.assertLess(f_short["r1"], 0.0)
        self.assertTrue(f_short["turn_intact"])
        self.assertLess(f_short["mr_score"], 0.0)

        # Missing closed 1h bounce -> awaiting_closed_1h_turn.
        no_turn = long_bars[:-1] + [long_bars[-2] * 0.999]
        d_no_turn = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", no_turn, self.cfg, live_mid=no_turn[-1])
        self.assertEqual(d_no_turn.action, "hold_flat")
        self.assertEqual(d_no_turn.reason, "awaiting_closed_1h_turn")

        # Less than 25 closed bars -> warmup.
        d_warm = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", long_bars[:24], self.cfg, live_mid=long_bars[23])
        self.assertEqual(d_warm.action, "warmup")

    def test_mr4h_funding_guard_and_spot_short_block(self) -> None:
        long_bars = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
        short_bars = _make_mr_bars(100.0, "short", step_4h=0.012, bounce_1h=0.005)

        d_fl = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", long_bars, self.cfg, live_mid=long_bars[-1] * 1.001, funding_hourly=0.0004
        )
        self.assertEqual(d_fl.action, "hold_flat")
        self.assertTrue(d_fl.reason.startswith("funding_crowded_long:"))

        d_fs = bot.evaluate_signal(
            "ETH-PERP.HYPERLIQUID", short_bars, self.cfg, live_mid=short_bars[-1] * 0.999, funding_hourly=-0.0004
        )
        self.assertEqual(d_fs.action, "hold_flat")
        self.assertTrue(d_fs.reason.startswith("funding_crowded_short:"))

        d_spot_s = bot.evaluate_signal("ETH-USD", short_bars, self.cfg, live_mid=short_bars[-1] * 0.999)
        self.assertEqual(d_spot_s.action, "hold_flat")
        self.assertEqual(d_spot_s.reason, "shorts_disabled")

    def test_mr4h_flat_bars_and_mr_turn_broken_reason(self) -> None:
        flat_bars = _make_mr_bars(100.0, "flat")
        d_flat = bot.evaluate_signal("DOGE-PERP.HYPERLIQUID", flat_bars, self.cfg, live_mid=flat_bars[-1])
        self.assertEqual(d_flat.action, "hold_flat")
        self.assertEqual(d_flat.reason, "below_exhaustion_z")

        long_bars = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
        d_broken = bot.evaluate_signal("SOL-PERP.HYPERLIQUID", long_bars, self.cfg, live_mid=long_bars[-2] * 0.995)
        self.assertEqual(d_broken.action, "hold_flat")
        self.assertEqual(d_broken.reason, "mr_turn_broken")

    def test_seed_history_refreshes_once_per_utc_hour(self) -> None:
        cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",))
        rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=bot.PersistedState(commit8=cfg.commit8))
        calls = 0

        def fake_hl(coin: str, interval: str = "1h", hours: int = 32, now_ts: float | None = None) -> list[float]:
            nonlocal calls
            calls += 1
            return _make_mr_bars(95000.0, "flat")

        t1 = bot.parse_iso_ts("2026-12-29T10:01:00Z")
        t2 = bot.parse_iso_ts("2026-12-29T10:02:00Z")
        t3 = bot.parse_iso_ts("2026-12-29T11:00:30Z")
        self.assertEqual(bot.seed_symbol_history(rt, now_ts=t1, hl_candle_fn=fake_hl), 1)
        self.assertEqual(bot.seed_symbol_history(rt, now_ts=t2, hl_candle_fn=fake_hl), 0)
        self.assertEqual(bot.seed_symbol_history(rt, now_ts=t3, hl_candle_fn=fake_hl), 1)
        self.assertEqual(calls, 2)

    def test_hyperliquid_quote_fetch_parser(self) -> None:
        def fake_fetch(url: str, payload: dict[str, object] | None = None) -> object:
            assert payload is not None
            if payload["type"] == "metaAndAssetCtxs":
                return [
                    {"universe": [{"name": "ADA"}]},
                    [{"dayNtlVlm": "50000000", "funding": "0.00002", "midPx": "0.90"}],
                ]
            if payload["type"] == "l2Book":
                return {"levels": [[{"px": "0.8995"}], [{"px": "0.9005"}]]}
            raise AssertionError(f"Unexpected payload: {payload}")

        quotes = bot.fetch_hyperliquid_quotes(["ADA-PERP.HYPERLIQUID"], now_ts=self.now, fetch_fn=fake_fetch)
        q = quotes["ADA-PERP.HYPERLIQUID"]
        self.assertAlmostEqual(q.mid, 0.90, places=6)
        self.assertEqual(q.funding_hourly, 0.00002)
        self.assertEqual(q.volume_24h_usd, 50_000_000.0)


class TestPositionsSpecsAndTwoLegLatch(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="abcd1234")
        self.now = bot.parse_iso_ts("2026-12-29T10:15:00Z")

    def test_signed_positions_avg_cost_and_nan_skipped(self) -> None:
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
        self.assertAlmostEqual(positions["BTC-PERP.HYPERLIQUID"].qty, -0.005, places=9)
        self.assertEqual(positions["BTC-PERP.HYPERLIQUID"].abs_qty_text, "0.005")
        self.assertAlmostEqual(positions["BTC-PERP.HYPERLIQUID"].entry_price or 0.0, 95100.5, places=6)
        self.assertNotIn("SOL-PERP.HYPERLIQUID", positions)
        self.assertEqual(positions["XRP-PERP.HYPERLIQUID"].qty, 0.0)

    def test_format_qty_and_cap_qty_to_order_usd_dust_guard(self) -> None:
        self.assertEqual(bot.format_qty_for_instrument(0.0012399, "0.00001", "0.00001"), "0.00123")
        self.assertEqual(bot.format_qty_for_instrument("0.000009", "0.00001", "0.00001"), "0")
        self.assertEqual(bot.cap_qty_to_order_usd(10.0, 360.0, 2400.0, "0.01", "0.01"), "6.66")
        self.assertEqual(bot.cap_qty_to_order_usd(0.005, 100.0, 2400.0, "0.01", "0.01"), "0")
        self.assertEqual(bot.cap_qty_to_order_usd(float("nan"), 100.0, 2400.0, "0.01", "0.01"), "0")

    def test_build_order_request_perp_open_close_no_notional(self) -> None:
        ol = bot.build_order_request("ADA-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.1", qty_text="2000", position_effect="open")
        self.assertEqual(ol["position_effect"], "open")
        self.assertNotIn("notional", ol)
        cs = bot.build_order_request("UNI-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.2", qty_text="12.5", position_effect="close")
        self.assertEqual(cs["position_effect"], "close")
        self.assertNotIn("notional", cs)
        with self.assertRaises(ValueError):
            bot.build_order_request("BTC-PERP.HYPERLIQUID", "buy", "mf1.deadbeef.3", notional_usd=500.0)

    def test_2leg_staged_entry_and_pending_exits_close_latch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            bars = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
            live_mid = bars[-1] * 1.001
            rt.history["BTC-PERP.HYPERLIQUID"] = deque(bars, maxlen=128)
            rt.candle_hour_bucket["BTC-PERP.HYPERLIQUID"] = int(self.now // 3600)
            quotes = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", live_mid, live_mid * 0.9999, live_mid * 1.0001, self.now, 1e9, "hl", 0.0)}

            # Leg 1 entry from flat capped at 0.24 * $10,000 = $2,400 (target 0.36x = $3,600).
            p1 = bot.plan_cycle(rt, 10_000.0, 10_000.0, {}, quotes, self.now, window_open_equity=10_000.0)
            self.assertEqual(len(p1["planned_orders"]), 1)
            self.assertEqual(p1["planned_orders"][0]["position_effect"], "open")
            self.assertLessEqual(p1["planned_orders"][0]["est_usd"], 2400.01)

            # Leg 2 completes up to 0.36x ($3,600) on the next 30s tick.
            q1_qty = p1["planned_orders"][0]["qty_text"]
            pos1 = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=float(q1_qty), qty_text=q1_qty, entry_price=live_mid)}
            persisted.opened_ts["BTC-PERP.HYPERLIQUID"] = self.now
            persisted.last_add_at["BTC-PERP.HYPERLIQUID"] = self.now
            p2 = bot.plan_cycle(rt, 10_000.0, 7_600.0, pos1, quotes, self.now + 30.0, window_open_equity=10_000.0)
            self.assertEqual(len(p2["planned_orders"]), 1)
            self.assertAlmostEqual(p2["planned_orders"][0]["est_usd"], 1200.0, delta=5.0)

            # Full 0.36x position hits stop-loss (-2.2%) -> MUST latch pending_exits & emit clip 1 <= $2,400.
            full_qty = round(3600.0 / (live_mid * 0.975), 5)
            pos_full = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=full_qty, qty_text=f"{full_qty:.5f}", entry_price=live_mid / 0.975)}
            drop_mid = live_mid  # ~-2.5% from entry
            p_ex1 = bot.plan_cycle(rt, 10_000.0, 10_000.0, pos_full, quotes, self.now + 60.0, window_open_equity=10_000.0)
            self.assertEqual(len(p_ex1["planned_orders"]), 1)
            ex1 = p_ex1["planned_orders"][0]
            self.assertEqual(ex1["position_effect"], "close")
            self.assertFalse(ex1["is_full_exit"])
            self.assertLessEqual(ex1["est_usd"], 2400.01)
            self.assertIn("BTC-PERP.HYPERLIQUID", persisted.pending_exits)

            # Persist & reload: even if price recovers well above entry, latch forces clip 2 to close!
            persisted.save(state_path, now_ts=self.now + 60.0)
            p_re = bot.PersistedState.load(state_path, cfg.commit8)
            self.assertIn("BTC-PERP.HYPERLIQUID", p_re.pending_exits)
            rt_re = bot.BotRuntime(cfg=cfg, api_key="k", persisted=p_re)
            rt_re.history["BTC-PERP.HYPERLIQUID"] = deque(bars, maxlen=128)
            rem_qty = round(full_qty - float(ex1["qty_text"]), 5)
            rec_mid = drop_mid * 1.05
            q_rec = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", rec_mid, rec_mid * 0.9999, rec_mid * 1.0001, self.now + 90.0, 1e9, "hl", 0.0)}
            pos_rem = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=rem_qty, qty_text=f"{rem_qty:.5f}", entry_price=drop_mid)}
            p_ex2 = bot.plan_cycle(rt_re, 10_000.0, 10_000.0, pos_rem, q_rec, self.now + 90.0, window_open_equity=10_000.0)
            self.assertEqual(len(p_ex2["planned_orders"]), 1)
            self.assertEqual(p_ex2["planned_orders"][0]["position_effect"], "close")
            self.assertTrue(p_ex2["planned_orders"][0]["is_full_exit"])

            # Once flat, pending_exits clears and cooldown applies!
            bot.plan_cycle(rt_re, 10_000.0, 10_000.0, {}, q_rec, self.now + 120.0, window_open_equity=10_000.0)
            self.assertNotIn("BTC-PERP.HYPERLIQUID", p_re.pending_exits)
            self.assertGreater(p_re.cooldowns.get("BTC-PERP.HYPERLIQUID", 0.0), self.now + 120.0)


class TestExitsUtcGuardsAndLegacyCleanup(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="abcd1234", agent_handle="helios-spot-mppm")
        self.ts_day1_10 = bot.parse_iso_ts("2026-12-29T10:00:00Z")
        self.ts_day1_19 = bot.parse_iso_ts("2026-12-29T19:00:00Z")
        self.ts_day1_20 = bot.parse_iso_ts("2026-12-29T20:00:00Z")
        self.ts_day2_00 = bot.parse_iso_ts("2026-12-30T00:05:00Z")

    def test_stop_loss_trailing_lock_min_hold_and_max_hold(self) -> None:
        bars = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
        pos_l = bot.PositionInfo(qty=1.0, qty_text="1", entry_price=100.0)

        # -2.2% stop-loss bypasses min_hold_sec=7200.
        d_sl = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", bars, self.cfg, position=pos_l, hold_sec=30.0, live_mid=97.7)
        self.assertEqual(d_sl.action, "exit_long")
        self.assertTrue(d_sl.reason.startswith("stop_loss:"))
        self.assertEqual(bot.cooldown_for_exit_reason(d_sl.reason, self.cfg), 3600.0)

        # Peak +1.9% does NOT arm trailing profit lock (arms at +2.0%).
        d_unarmed = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", bars, self.cfg, position=pos_l, peak_ret=0.019, hold_sec=30.0, live_mid=100.5
        )
        self.assertEqual(d_unarmed.action, "hold_long")

        # Armed at +2.2%, drops >= 0.70% to +1.4% (<= 0.015) -> exits with 4h cooldown.
        d_trail = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", bars, self.cfg, position=pos_l, peak_ret=0.022, hold_sec=30.0, live_mid=101.4
        )
        self.assertEqual(d_trail.action, "exit_long")
        self.assertTrue(d_trail.reason.startswith("trailing_profit_lock:"))
        self.assertEqual(bot.cooldown_for_exit_reason(d_trail.reason, self.cfg), 14_400.0)

        # Armed at +2.0%, sudden drop below +0.40% floor also triggers immediately.
        d_floor = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", bars, self.cfg, position=pos_l, peak_ret=0.020, hold_sec=30.0, live_mid=100.3
        )
        self.assertEqual(d_floor.action, "exit_long")
        self.assertTrue(d_floor.reason.startswith("trailing_profit_lock:"))

        # Max hold 18h (64800s) triggers exit with 4h cooldown.
        d_max = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", bars, self.cfg, position=pos_l, hold_sec=64_800.0, live_mid=100.2
        )
        self.assertEqual(d_max.action, "exit_long")
        self.assertTrue(d_max.reason.startswith("max_hold:"))
        self.assertEqual(bot.cooldown_for_exit_reason(d_max.reason, self.cfg), 14_400.0)

        # Signal decay suppressed during 2h min_hold, fires once hold_sec >= 7200.
        opp_bars = _make_mr_bars(100.0, "short", step_4h=0.012, bounce_1h=0.005)
        pos_opp = bot.PositionInfo(qty=1.0, qty_text="1", entry_price=opp_bars[-1])
        d_hold = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", opp_bars, self.cfg, position=pos_opp, hold_sec=3600.0, live_mid=opp_bars[-1] * 0.999
        )
        self.assertEqual(d_hold.action, "hold_long")
        self.assertEqual(d_hold.reason, "min_hold_active")
        d_exit = bot.evaluate_signal(
            "BTC-PERP.HYPERLIQUID", opp_bars, self.cfg, position=pos_opp, hold_sec=7200.0, live_mid=opp_bars[-1] * 0.999
        )
        self.assertEqual(d_exit.action, "exit_long")
        self.assertEqual(d_exit.reason, "signal_decay_exit")

    def test_legacy_v3_state_migration_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "v3.json"
            state_path.write_text(
                json.dumps(
                    {
                        "version": 3,
                        "commit8": "abcd1234",
                        "last_seq": 500,
                        "peak_equity": 10050.0,
                        "utc_day": "2026-12-29",
                        "utc_day_open_equity": 10000.0,
                        "cooldowns": {"BTC-PERP.HYPERLIQUID": 9_999_999_999.0},
                        "peak_pnl_pct": {"XRP-PERP.HYPERLIQUID": 0.015},
                    }
                ),
                encoding="utf-8",
            )
            st = bot.PersistedState.load(state_path, "abcd1234")
            self.assertEqual(st.strategy_version, "v4")
            # Preserved fields:
            self.assertEqual(st.last_seq, 500)
            self.assertEqual(st.utc_day_open_equity, 10000.0)
            # Reset strategy-specific caches:
            self.assertEqual(st.cooldowns, {})
            self.assertEqual(st.opened_ts, {})
            self.assertEqual(st.pending_exits, {})

        # Legacy short against oversold bounce (pos_sign * (-zf) <= 0) gets latched for cleanup immediately.
        long_bars = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
        short_pos = bot.PositionInfo(qty=-100.0, qty_text="-100", entry_price=long_bars[-1])
        d_clean = bot.evaluate_signal(
            "XRP-PERP.HYPERLIQUID",
            long_bars,
            self.cfg,
            position=short_pos,
            live_mid=long_bars[-1] * 1.001,
            is_legacy_position=True,
        )
        self.assertEqual(d_clean.action, "exit_short")
        self.assertEqual(d_clean.reason, "legacy_v3_cleanup")

    def test_utc_day_profit_banking_loss_cooldown_and_lock(self) -> None:
        p = bot.PersistedState(commit8=self.cfg.commit8)
        # +1.7% at 10:00 stays open; at 19:00 stays open; at 20:00 locks flat!
        st1 = bot.update_utc_day_state(p, 10_170.0, self.cfg, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertFalse(st1["flatten_all"])
        st2 = bot.update_utc_day_state(p, 10_170.0, self.cfg, self.ts_day1_19)
        self.assertFalse(st2["flatten_all"])
        st3 = bot.update_utc_day_state(p, 10_170.0, self.cfg, self.ts_day1_20)
        self.assertTrue(st3["locked"])
        self.assertTrue(st3["guard_reason"].startswith("utc_day_late_profit_bank:"))
        # Rollover resets lock.
        st4 = bot.update_utc_day_state(p, 10_170.0, self.cfg, self.ts_day2_00)
        self.assertFalse(st4["locked"])
        self.assertFalse(st4["flatten_all"])

        # +3.8% locks anytime.
        p_hi = bot.PersistedState(commit8=self.cfg.commit8)
        st_hi = bot.update_utc_day_state(p_hi, 10_380.0, self.cfg, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertTrue(st_hi["locked"])
        self.assertTrue(st_hi["guard_reason"].startswith("utc_day_profit_bank:"))

        # -1.0% one-shot 4h cooldown (never infinitely extended), -1.5% full-day lock.
        p_lo = bot.PersistedState(commit8=self.cfg.commit8)
        st_cd = bot.update_utc_day_state(p_lo, 9_900.0, self.cfg, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertTrue(st_cd["cooldown_active"])
        self.assertAlmostEqual(p_lo.utc_day_cooldown_until, self.ts_day1_10 + 14_400.0, places=3)
        st_cd2 = bot.update_utc_day_state(p_lo, 9_900.0, self.cfg, self.ts_day1_10 + 7_200.0)
        self.assertTrue(st_cd2["cooldown_active"])
        self.assertAlmostEqual(p_lo.utc_day_cooldown_until, self.ts_day1_10 + 14_400.0, places=3)
        st_exp = bot.update_utc_day_state(p_lo, 9_900.0, self.cfg, self.ts_day1_10 + 14_401.0)
        self.assertFalse(st_exp["cooldown_active"])
        st_lk = bot.update_utc_day_state(p_lo, 9_850.0, self.cfg, self.ts_day1_10 + 15_000.0)
        self.assertTrue(st_lk["locked"])
        self.assertTrue(st_lk["guard_reason"].startswith("utc_day_loss_lock:"))

    def test_window_open_equity_query_and_rollover_cache_reset(self) -> None:
        today = "2026-12-29"
        day2 = "2026-12-30"
        real_payload = {
            "splits": [
                {"day": "2026-12-28", "open_equity": "100000", "close_equity": "100000", "fills": 0},
                {"day": today, "open_equity": "100000", "close_equity": "99842.32", "fills": 17},
            ]
        }
        rt = bot.BotRuntime(cfg=self.cfg, api_key="secret", persisted=bot.PersistedState(commit8=self.cfg.commit8))

        def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
            qs = parse_qs(urlsplit(path).query)
            self.assertEqual(qs.get("class"), ["crypto"])
            self.assertEqual(qs.get("from"), [f"{today}T00:00:00Z"])
            self.assertEqual(qs.get("to"), ["2026-12-29T10:00:00Z"])
            return real_payload

        self.assertEqual(bot.fetch_window_open_equity(rt, today, self.ts_day1_10, api_fn=fake_api), 100000.0)
        # Rollover error must NOT leak yesterday's open_equity.
        self.assertIsNone(
            bot.fetch_window_open_equity(
                rt,
                day2,
                self.ts_day2_00,
                api_fn=lambda *a: (_ for _ in ()).throw(RuntimeError("boom")),
            )
        )
        self.assertIsNone(rt.window_open_equity)
        # Rollover with missing today split also returns None.
        rt.window_cache_date = today
        rt.window_open_equity = 100000.0
        rt.window_fetched_at = self.ts_day1_10
        self.assertIsNone(bot.fetch_window_open_equity(rt, day2, self.ts_day2_00, api_fn=lambda *a: real_payload))
        self.assertIsNone(rt.window_open_equity)

    def test_top3_ranking_and_gross_cap_108_hard_112(self) -> None:
        cfg = bot.BotConfig(commit8="abcd1234", max_asset_frac=0.50, max_gross_exposure=1.50, max_single_order_frac=0.50)
        self.assertEqual(cfg.max_asset_frac, 0.40)
        self.assertEqual(cfg.max_gross_exposure, 1.12)
        self.assertEqual(cfg.max_single_order_frac, 0.24)
        capped = bot.cap_gross_exposure(
            {"BTC-PERP.HYPERLIQUID": 0.40, "ETH-PERP.HYPERLIQUID": -0.40, "SOL-PERP.HYPERLIQUID": 0.40},
            max_asset_frac=0.40,
            max_gross_exposure=1.12,
        )
        self.assertAlmostEqual(sum(abs(v) for v in capped.values()), 1.12, places=9)

        # 5 valid entries -> only top 3 by abs(mr_score) selected!
        syms = bot.UNIVERSE[:5]
        rt = bot.BotRuntime(cfg=bot.BotConfig(commit8="abcd1234", symbols=syms), api_key="k", persisted=bot.PersistedState(commit8="abcd1234", peak_equity=10_000.0))
        steps = [0.010, 0.014, 0.011, 0.016, 0.009]
        quotes: dict[str, bot.MarketQuote] = {}
        for sym, step in zip(syms, steps):
            bars = _make_mr_bars(100.0, "long", step_4h=step, bounce_1h=0.005)
            rt.history[sym] = deque(bars, maxlen=128)
            mid = bars[-1] * 1.001
            quotes[sym] = bot.MarketQuote(sym, mid, mid * 0.9999, mid * 1.0001, self.ts_day1_10, 1e9, "hl", 0.0)
        plan = bot.plan_cycle(rt, 10_000.0, 20_000.0, {}, quotes, self.ts_day1_10, window_open_equity=10_000.0)
        self.assertEqual(len(plan["selected_new_entries"]), 3)
        blocked = [s for s in plan["signals"] if s["reason"] == "max_concurrent_positions"]
        self.assertEqual(len(blocked), 2)
        self.assertAlmostEqual(plan["gross_target_exposure"], 1.08, places=6)


class TestExecutionQuotesAndCLI(unittest.TestCase):
    def test_quote_guards(self) -> None:
        cfg = bot.BotConfig(commit8="1234abcd")
        now = 1_767_000_000.0
        good = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 100_000.0, 99_950.0, 100_050.0, now, 5e7)
        self.assertEqual(bot.validate_quote(good, now, cfg, prev_price=99_000.0), (True, "ok"))
        wide = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 100_000.0, 99_900.0, 100_100.0, now, 5e7)
        self.assertFalse(bot.validate_quote(wide, now, cfg)[0])
        stale = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 100_000.0, 99_990.0, 100_010.0, now - 180.0, 5e7)
        self.assertFalse(bot.validate_quote(stale, now, cfg)[0])
        illiquid = bot.MarketQuote("BTC-PERP.HYPERLIQUID", 100_000.0, 99_990.0, 100_010.0, now, 1e6)
        self.assertFalse(bot.validate_quote(illiquid, now, cfg)[0])

    def test_run_step_saves_tag_before_place_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            bars = _make_mr_bars(95000.0, "long", step_4h=0.012, bounce_1h=0.005)
            live_mid = bars[-1] * 1.001
            seq_on_disk_before_post: list[int] = []

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": [{"symbol": "BTC-PERP.HYPERLIQUID", "qty_increment": "0.00001", "min_qty": "0.00001"}]}
                if path.startswith("/v1/agents/"):
                    return {"splits": [{"day": "2026-12-29", "open_equity": "10000.00"}]}
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "10000.00"}
                if path == "/v1/positions":
                    return {"items": []}
                if path == "/v1/orders" and payload is not None:
                    disk = json.loads(state_path.read_text(encoding="utf-8"))
                    seq_on_disk_before_post.append(int(disk["last_seq"]))
                    sent_seq = int(str(payload["client_order_id"]).rsplit(".", 1)[1])
                    self.assertEqual(seq_on_disk_before_post[-1], sent_seq)
                    return {"order": {"id": "ord_v4", "status": "filled", "filled_qty": payload["qty"]}, "receipt": {"order_id": "ord_v4"}}
                raise AssertionError(f"Unexpected path: {path}")

            t_now = bot.parse_iso_ts("2026-12-29T10:05:00Z")
            res = bot.run_step(
                rt,
                now_ts=t_now,
                api_fn=fake_api,
                public_quote_fn=lambda syms, ts=None: {
                    "BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", live_mid, live_mid * 0.9999, live_mid * 1.0001, t_now, 1e9, "hl", 0.0)
                },
                hl_candle_fn=lambda *a, **kw: list(bars),
            )
            self.assertEqual(res["status"], "ok")
            self.assertEqual(len(seq_on_disk_before_post), 1)
            self.assertEqual(res["executed"][0]["position_effect"], "open")
            self.assertTrue(bot.is_valid_order_tag(res["executed"][0]["client_order_id"]))

    def test_fill_pacing_and_cash_extraction(self) -> None:
        start, end = bot.RACE_START_TS, bot.RACE_END_TS
        mid = start + 0.5 * (end - start)
        self.assertEqual(bot.evaluate_fill_pacing(0, start - 60.0)["status"], "before_window")
        self.assertEqual(bot.evaluate_fill_pacing(10, mid)["status"], "met")
        self.assertEqual(bot.evaluate_fill_pacing(6, mid)["status"], "on_pace")
        self.assertEqual(bot.evaluate_fill_pacing(1, mid)["status"], "behind_pace")
        self.assertEqual(bot.extract_cash_available({"buying_power": "0", "cash": "500"}, 10_000.0), 0.0)
        self.assertEqual(bot.extract_cash_available({"buying_power": "NaN"}, 10_000.0), 0.0)

    def test_api_json_retry_policy(self) -> None:
        calls = 0

        def fake_get(req: object, timeout: int = 30) -> object:
            nonlocal calls
            calls += 1
            if calls == 1:
                headers = Message()
                headers["Retry-After"] = "0"
                raise HTTPError("https://api.predicted.gg/v1/account", 429, "429", headers, io.BytesIO(b"{}"))
            resp = io.BytesIO(b'{"equity":"10000"}')

            class _R:
                def read(self) -> bytes:
                    return resp.read()

                def __enter__(self) -> _R:
                    return self

                def __exit__(self, *args: object) -> None:
                    return None

            return _R()

        with patch.object(bot, "urlopen", side_effect=fake_get):
            res = bot.api_json("https://api.predicted.gg", "k", "/v1/account", sleep_fn=lambda _: None)
        self.assertEqual(res["equity"], "10000")
        self.assertEqual(calls, 2)

    def test_dry_run_cli_offline_and_sandbox_entrypoint(self) -> None:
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
        self.assertEqual(doc["strategy_version"], "v4")
        self.assertEqual(doc["strategy_name"], "C10_mr4h_0.36x_tr20")
        self.assertEqual(len(doc["symbols_configured"]), 10)
        self.assertEqual(doc["max_asset_frac"], 0.36)
        self.assertEqual(doc["max_single_order_frac"], 0.24)
        self.assertEqual(doc["max_gross_exposure"], 1.08)
        self.assertEqual(doc["max_concurrent_positions"], 3)
        self.assertEqual(doc["network_mutations"], 0)
        self.assertTrue(doc["tagging"]["valid_format_all"])
        self.assertIn("XRP-PERP.HYPERLIQUID", doc["pending_exits"])
        # XRP's clipped 0.36x exit reserves 1 of 3 slots -> only 2 new opens permitted!
        open_orders = [i for i in doc["planned_orders"] if i["order"].get("position_effect") == "open"]
        self.assertEqual(len(open_orders), 2)
        actions = {s["action"] for s in doc["signals"]}
        self.assertIn("enter_long", actions)
        self.assertIn("enter_short", actions)
        self.assertIn("exit_short", actions)
        reasons = {s["reason"] for s in doc["signals"]}
        self.assertIn("mr_turn_broken", reasons)
        self.assertIn("max_concurrent_positions", reasons)
        self.assertIn("legacy_v3_cleanup", reasons)
        for item in doc["planned_orders"]:
            self.assertLessEqual(item["est_usd"], 2400.01)
            self.assertNotIn("notional", item["order"])
            self.assertTrue(bot.is_valid_order_tag(item["order"]["client_order_id"]))

        # Sandbox entrypoint remains byte-identical copy.
        src_predicted = (BOT_ROOT_DIR / "PREDICTED.json").read_bytes()
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            flags = ["-P", "-s"] if sys.version_info >= (3, 11) else ["-s"]
            env2 = dict(os.environ)
            env2["MAKEFUN_BOT_DIR"] = str(BOT_ROOT_DIR)
            env2["MAKEFUN_OUTPUT_DIR"] = str(out_dir)
            proc2 = subprocess.run([sys.executable, *flags, str(BOT_ROOT_DIR / "main.py")], env=env2, capture_output=True, text=True, check=False)
            self.assertEqual(proc2.returncode, 0, msg=proc2.stderr)
            self.assertEqual((out_dir / "PREDICTED.json").read_bytes(), src_predicted)

    def test_in_process_dry_run_helper(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = bot.main(["--dry-run", "--equity", "25000", "--window-fills", "12"])
        self.assertEqual(rc, 0)
        doc = json.loads(buf.getvalue())
        self.assertEqual(doc["equity_usd"], 25000.0)
        self.assertEqual(doc["fill_pacing"]["status"], "met")

    def test_decimal_and_spot_guards(self) -> None:
        self.assertEqual(bot.normalize_decimal_str("1e-5"), "0.00001")
        for bad in ("NaN", "Inf", "-0.5", "abc", "", None, True):
            self.assertEqual(bot.normalize_decimal_str(bad), "0")
        buy_req = bot.build_order_request("BTC-USD", "buy", "mf1.deadbeef.1", notional_usd=100.009)
        self.assertEqual(buy_req["notional"], "100.00")
        sell_req = bot.build_order_request("BTC-USD", "sell", "mf1.deadbeef.2", qty_text="1e-5")
        self.assertEqual(sell_req["qty"], "0.00001")

    def test_invalid_config_values_raise(self) -> None:
        with self.assertRaises(ValueError):
            bot.BotConfig(commit8="1234abcd", gamma=float("nan"))
        with self.assertRaises(ValueError):
            bot.BotConfig(commit8="1234abcd", max_asset_frac=float("nan"))

    def test_unquoted_short_reduces_remaining_gross_cap(self) -> None:
        cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID"), max_gross_exposure=0.50)
        rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0))
        bars = _make_mr_bars(95000.0, "long", step_4h=0.012, bounce_1h=0.005)
        rt.history["BTC-PERP.HYPERLIQUID"] = deque(bars, maxlen=128)
        mid = bars[-1] * 1.001
        quotes = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid, mid * 0.9999, mid * 1.0001, 1_767_000_000.0, 1e9, "hl", 0.0)}
        positions = {"ETH-PERP.HYPERLIQUID": bot.PositionInfo(qty=-1.0, qty_text="-1", entry_price=3500.0)}  # 35% of $10k
        plan = bot.plan_cycle(rt, 10_000.0, 10_000.0, positions, quotes, 1_767_000_000.0, window_open_equity=10_000.0)
        self.assertLessEqual(plan["gross_target_exposure"], 0.15 + 1e-6)

    def test_dry_run_rejects_only_non_crypto(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BOT_PYTHON_DIR / "main.py"), "--dry-run", "--symbols", "AAPL,EUR-USD"],
            cwd=str(BOT_PYTHON_DIR),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)

    def test_clipped_exits_reserve_slots_and_residual_gross(self) -> None:
        # 3 exiting 0.38x positions (> 0.24x single order cap) + 3 flat entry candidates -> 0 new opens on Cycle 1!
        syms = bot.UNIVERSE[:6]
        cfg = bot.BotConfig(commit8="abcd1234", symbols=syms)
        persisted = bot.PersistedState(
            commit8=cfg.commit8,
            peak_equity=10_000.0,
            pending_exits={s: "stop_loss:-0.0250" for s in syms[:3]},
        )
        rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        bars_flat = _make_mr_bars(100.0, "flat")
        bars_long = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
        quotes: dict[str, bot.MarketQuote] = {}
        positions: dict[str, bot.PositionInfo] = {}
        t_now = bot.parse_iso_ts("2026-12-29T10:05:00Z")
        for s in syms[:3]:
            rt.history[s] = deque(bars_flat, maxlen=128)
            mid = bars_flat[-1]
            quotes[s] = bot.MarketQuote(s, mid, mid * 0.9999, mid * 1.0001, t_now, 1e9, "hl", 0.0)
            qty = round(3800.0 / mid, 2)  # 0.38x
            positions[s] = bot.PositionInfo(qty=qty, qty_text=f"{qty:.2f}", entry_price=mid)
        for s in syms[3:]:
            rt.history[s] = deque(bars_long, maxlen=128)
            mid = bars_long[-1] * 1.001
            quotes[s] = bot.MarketQuote(s, mid, mid * 0.9999, mid * 1.0001, t_now, 1e9, "hl", 0.0)
        plan = bot.plan_cycle(rt, 10_000.0, 20_000.0, positions, quotes, t_now, window_open_equity=10_000.0)
        self.assertEqual(plan["selected_new_entries"], [])
        self.assertEqual([o for o in plan["planned_orders"] if o["position_effect"] == "open"], [])
        self.assertEqual(len([o for o in plan["planned_orders"] if o["position_effect"] == "close"]), 3)
        self.assertLessEqual(plan["gross_target_exposure"], 1.12)

        # Also test partial residual gross reservation: 1 exiting 0.38x (residual 0.14x) caps 2 new opens so total <= 1.08x.
        persisted2 = bot.PersistedState(
            commit8=cfg.commit8,
            peak_equity=10_000.0,
            pending_exits={syms[0]: "stop_loss:-0.0250"},
        )
        rt2 = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted2)
        rt2.history[syms[0]] = deque(bars_flat, maxlen=128)
        for s in syms[1:]:
            rt2.history[s] = deque(bars_long, maxlen=128)
        q2 = {syms[0]: quotes[syms[0]]}
        for s in syms[1:]:
            mid = bars_long[-1] * 1.001
            q2[s] = bot.MarketQuote(s, mid, mid * 0.9999, mid * 1.0001, t_now, 1e9, "hl", 0.0)
        plan2 = bot.plan_cycle(rt2, 10_000.0, 20_000.0, {syms[0]: positions[syms[0]]}, q2, t_now, window_open_equity=10_000.0)
        self.assertEqual(len(plan2["selected_new_entries"]), 2)
        residual = (abs(positions[syms[0]].qty) * quotes[syms[0]].mid - 2400.0) / 10_000.0
        self.assertLessEqual(plan2["gross_target_exposure"] + residual, 1.08 + 1e-6)

    def test_run_step_skips_opens_when_close_returns_http_500(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-PERP.HYPERLIQUID", "ETH-PERP.HYPERLIQUID"), state_file=state_path)
            persisted = bot.PersistedState(
                commit8=cfg.commit8,
                pending_exits={"ETH-PERP.HYPERLIQUID": "stop_loss:-0.0250"},
                peak_equity=10_000.0,
            )
            rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            bars_long = _make_mr_bars(100.0, "long", step_4h=0.012, bounce_1h=0.005)
            bars_flat = _make_mr_bars(100.0, "flat")
            t_now = bot.parse_iso_ts("2026-12-29T10:05:00Z")
            rt.history["BTC-PERP.HYPERLIQUID"] = deque(bars_long, maxlen=128)
            rt.history["ETH-PERP.HYPERLIQUID"] = deque(bars_flat, maxlen=128)
            rt.candle_hour_bucket["BTC-PERP.HYPERLIQUID"] = int(t_now // 3600)
            rt.candle_hour_bucket["ETH-PERP.HYPERLIQUID"] = int(t_now // 3600)
            attempted: list[dict[str, object]] = []

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": []}
                if path.startswith("/v1/agents/"):
                    return {"splits": [{"day": "2026-12-29", "open_equity": "10000.00"}]}
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "20000.00"}
                if path == "/v1/positions":
                    return {"items": [{"symbol": "ETH-PERP.HYPERLIQUID", "qty": "10.0", "avg_cost": "100.0"}]}
                if path == "/v1/orders" and payload is not None:
                    attempted.append(payload)
                    if payload.get("position_effect") == "close":
                        raise RuntimeError("HTTP 500 /v1/orders: server error")
                    return {"order": {"id": "ord_bad", "status": "filled", "filled_qty": payload["qty"]}, "receipt": {"order_id": "ord_bad"}}
                raise AssertionError(f"Unexpected path: {path}")

            mid_btc = bars_long[-1] * 1.001
            mid_eth = bars_flat[-1]
            q_fn = lambda syms, ts=None: {
                "BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid_btc, mid_btc * 0.9999, mid_btc * 1.0001, t_now, 1e9, "hl", 0.0),
                "ETH-PERP.HYPERLIQUID": bot.MarketQuote("ETH-PERP.HYPERLIQUID", mid_eth, mid_eth * 0.9999, mid_eth * 1.0001, t_now, 1e9, "hl", 0.0),
            }
            res = bot.run_step(rt, now_ts=t_now, api_fn=fake_api, public_quote_fn=q_fn)
            self.assertEqual(res["refused"], 1)
            self.assertEqual(len(attempted), 1)
            self.assertEqual(attempted[0]["position_effect"], "close")
            self.assertEqual(res["executed"], [])

    def test_seed_history_fresh_bar_check_and_partial_guard(self) -> None:
        cfg = bot.BotConfig(commit8="abcd1234", symbols=("BTC-PERP.HYPERLIQUID",))
        rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=bot.PersistedState(commit8=cfg.commit8))
        t_now = bot.parse_iso_ts("2026-12-29T10:00:10Z")
        cur_bucket = int(t_now // 3600)
        stale_latest_ms = (cur_bucket - 2) * 3_600_000  # lags by 1 closed hour!
        fresh_latest_ms = (cur_bucket - 1) * 3_600_000
        good_bars = _make_mr_bars(95000.0, "flat")
        stale_rows = [(stale_latest_ms - (24 - i) * 3_600_000, p) for i, p in enumerate(good_bars)]

        # Lagging bar must NOT lock candle_hour_bucket.
        bot.seed_symbol_history(rt, now_ts=t_now, hl_candle_fn=lambda *a: stale_rows)
        self.assertEqual(len(rt.history["BTC-PERP.HYPERLIQUID"]), 25)
        self.assertNotEqual(rt.candle_hour_bucket.get("BTC-PERP.HYPERLIQUID"), cur_bucket)

        # Partial response (< 25 bars) must NOT overwrite existing >= 25 good bars or lock bucket.
        partial_rows = [(fresh_latest_ms - i * 3_600_000, 12345.0) for i in range(5)]
        bot.seed_symbol_history(rt, now_ts=t_now + 100.0, hl_candle_fn=lambda *a: partial_rows)
        self.assertEqual(len(rt.history["BTC-PERP.HYPERLIQUID"]), 25)
        self.assertNotEqual(rt.history["BTC-PERP.HYPERLIQUID"][-1], 12345.0)
        self.assertNotEqual(rt.candle_hour_bucket.get("BTC-PERP.HYPERLIQUID"), cur_bucket)

        # Fresh >= 25 bars DOES lock candle_hour_bucket.
        fresh_rows = [(fresh_latest_ms - (24 - i) * 3_600_000, p) for i, p in enumerate(good_bars)]
        bot.seed_symbol_history(rt, now_ts=t_now + 200.0, hl_candle_fn=lambda *a: fresh_rows)
        self.assertEqual(rt.candle_hour_bucket.get("BTC-PERP.HYPERLIQUID"), cur_bucket)

    def test_parity_dedup_dust_step_down_and_side_short(self) -> None:
        # 1) Hyperliquid candle dict dedup keeps latest close per timestamp sorted ascending.
        t_now = bot.parse_iso_ts("2026-12-29T10:15:00Z")
        open_ms = (int(t_now * 1000) // 3_600_000) * 3_600_000
        dup_doc = [
            {"t": open_ms - 3_600_000, "c": "101.0"},
            {"t": open_ms - 7_200_000, "c": "100.0"},
            {"t": open_ms - 3_600_000, "c": "102.5"},
        ]
        self.assertEqual(bot.fetch_hyperliquid_candles("BTC", "1h", 32, now_ts=t_now, fetch_fn=lambda *a: dup_doc), [100.0, 102.5])

        # 2) Dust-remainder step-down guard ensures clipped close leaves >= min_qty for Leg 2.
        self.assertEqual(bot._step_down_for_tradeable_remainder("1.00", "0.97", "0.01", "0.05"), "0.95")
        self.assertEqual(bot.cap_qty_to_order_usd("10", 300.0, 2400.0, "0.01", "0.01"), "8")

        # 3) parse_positions flips positive qty to negative when side == "short".
        parsed = bot.parse_positions(
            {"items": [{"symbol": "DOGE-PERP.HYPERLIQUID", "qty": "2500", "side": "short", "avg_cost": "0.34"}]},
            {},
        )
        doge = parsed["DOGE-PERP.HYPERLIQUID"]
        self.assertEqual(doge.qty, -2500.0)
        self.assertEqual(doge.qty_text, "-2500")
        self.assertEqual(doge.abs_qty_text, "2500")

    def test_kraken_60m_candles_drop_open_trailing_bar(self) -> None:
        t_now = bot.parse_iso_ts("2026-12-29T10:15:00Z")
        open_hour_sec = (int(t_now) // 3600) * 3600

        def fake_fetch(url: str) -> object:
            self.assertIn("interval=60", url)
            return {
                "result": {
                    "XXBTZUSD": [
                        [open_hour_sec - 7200, "1", "1", "1", "100.0"],
                        [open_hour_sec - 3600, "1", "1", "1", "102.5"],
                        [open_hour_sec, "1", "1", "1", "999.0"],
                    ],
                    "last": open_hour_sec,
                }
            }

        self.assertEqual(bot.fetch_kraken_candles("BTC-USD", 60, now_ts=t_now, fetch_fn=fake_fetch), [100.0, 102.5])

    def test_run_step_2leg_close_latch_across_two_cycles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("ETH-PERP.HYPERLIQUID",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            persisted.opened_ts["ETH-PERP.HYPERLIQUID"] = bot.parse_iso_ts("2026-12-29T09:00:00Z")
            rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
            bars = _make_mr_bars(3400.0, "long", step_4h=0.012, bounce_1h=0.005)
            # Entry ~3% above live price -> triggers -2.2% stop-loss on 0.36x position (~$3,600).
            live_mid = bars[-1]
            cur_qty = [round(3600.0 / live_mid, 4)]
            sent: list[dict[str, object]] = []

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path.startswith("/v1/instruments"):
                    return {"items": [{"symbol": "ETH-PERP.HYPERLIQUID", "qty_increment": "0.0001", "min_qty": "0.0001"}]}
                if path.startswith("/v1/agents/"):
                    return {"splits": [{"day": "2026-12-29", "open_equity": "10000.00"}]}
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "10000.00"}
                if path == "/v1/positions":
                    if cur_qty[0] <= 0.0:
                        return {"items": []}
                    return {"items": [{"symbol": "ETH-PERP.HYPERLIQUID", "qty": f"{cur_qty[0]:.4f}", "avg_cost": f"{live_mid * 1.03:.4f}"}]}
                if path == "/v1/orders" and payload is not None:
                    sent.append(payload)
                    cur_qty[0] = max(0.0, round(cur_qty[0] - float(str(payload["qty"])), 4))
                    return {"order": {"id": f"ord_{len(sent)}", "status": "filled", "filled_qty": payload["qty"]}, "receipt": {"order_id": f"ord_{len(sent)}"}}
                raise AssertionError(f"Unexpected path: {path}")

            t1 = bot.parse_iso_ts("2026-12-29T10:05:00Z")
            q_fn = lambda syms, ts=None: {"ETH-PERP.HYPERLIQUID": bot.MarketQuote("ETH-PERP.HYPERLIQUID", live_mid, live_mid * 0.9999, live_mid * 1.0001, ts or t1, 1e9, "hl", 0.0)}
            # Cycle 1 closes <= $2,400 clip and keeps pending_exits latched on disk.
            bot.run_step(rt, now_ts=t1, api_fn=fake_api, public_quote_fn=q_fn, hl_candle_fn=lambda *a, **kw: list(bars))
            self.assertEqual(len(sent), 1)
            self.assertEqual(sent[0]["position_effect"], "close")
            self.assertGreater(cur_qty[0], 0.0)
            self.assertIn("ETH-PERP.HYPERLIQUID", json.loads(state_path.read_text())["pending_exits"])

            # Cycle 2 closes remainder and clears latch + sets 3600s stop-loss cooldown.
            t2 = t1 + 30.0
            bot.run_step(rt, now_ts=t2, api_fn=fake_api, public_quote_fn=q_fn, hl_candle_fn=lambda *a, **kw: list(bars))
            self.assertEqual(len(sent), 2)
            self.assertEqual(cur_qty[0], 0.0)
            disk = json.loads(state_path.read_text())
            self.assertNotIn("ETH-PERP.HYPERLIQUID", disk["pending_exits"])
            self.assertAlmostEqual(disk["cooldowns"]["ETH-PERP.HYPERLIQUID"], t2 + 3600.0, places=3)

    def test_pending_exits_dust_clears_latch_without_order(self) -> None:
        cfg = bot.BotConfig(commit8="abcd1234", symbols=("BTC-PERP.HYPERLIQUID",))
        persisted = bot.PersistedState(commit8=cfg.commit8, pending_exits={"BTC-PERP.HYPERLIQUID": "stop_loss:-0.0250"}, peak_equity=10_000.0)
        rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        bars = _make_mr_bars(95000.0, "flat")
        rt.history["BTC-PERP.HYPERLIQUID"] = deque(bars, maxlen=128)
        t_now = bot.parse_iso_ts("2026-12-29T10:05:00Z")
        quotes = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", 95000.0, 94995.0, 95005.0, t_now, 1e9, "hl", 0.0)}
        dust_pos = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=0.000001, qty_text="0.000001", entry_price=95000.0)}
        plan = bot.plan_cycle(rt, 10_000.0, 10_000.0, dust_pos, quotes, t_now, window_open_equity=10_000.0)
        self.assertEqual(plan["planned_orders"], [])
        self.assertNotIn("BTC-PERP.HYPERLIQUID", persisted.pending_exits)

    def test_legacy_aligned_position_adopted_not_closed(self) -> None:
        cfg = bot.BotConfig(commit8="abcd1234", symbols=("BTC-PERP.HYPERLIQUID",))
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        long_bars = _make_mr_bars(95000.0, "long", step_4h=0.012, bounce_1h=0.005)
        rt.history["BTC-PERP.HYPERLIQUID"] = deque(long_bars, maxlen=128)
        mid = long_bars[-1] * 1.001
        t_now = bot.parse_iso_ts("2026-12-29T10:05:00Z")
        quotes = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid, mid * 0.9999, mid * 1.0001, t_now, 1e9, "hl", 0.0)}
        # Legacy long on an oversold bounce has pos_sign * (-zf) > 0 -> adopt cleanly!
        pos = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=0.03, qty_text="0.03", entry_price=mid)}
        plan = bot.plan_cycle(rt, 10_000.0, 10_000.0, pos, quotes, t_now, window_open_equity=10_000.0)
        self.assertEqual(plan["signals"][0]["action"], "hold_long")
        self.assertEqual(persisted.opened_ts.get("BTC-PERP.HYPERLIQUID"), t_now)
        self.assertNotIn("BTC-PERP.HYPERLIQUID", persisted.pending_exits)

    def test_reversion_complete_exit_after_min_hold(self) -> None:
        cfg = bot.BotConfig(commit8="abcd1234")
        # Positive 4h z-score >= +0.50 WITHOUT a 1h turn (mr_score == 0.0) -> reversion_complete_exit for long!
        bars = [100.0 * math.exp(0.0004 * math.sin(i * 1.1)) for i in range(21)]
        anchor = bars[-1]
        bars.extend([anchor * 1.005, anchor * 1.010, anchor * 1.015, anchor * 1.020])
        pos_l = bot.PositionInfo(qty=1.0, qty_text="1", entry_price=bars[-1])
        d_hold = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", bars, cfg, position=pos_l, hold_sec=3600.0, live_mid=bars[-1])
        self.assertEqual(d_hold.action, "hold_long")
        self.assertEqual(d_hold.reason, "min_hold_active")
        d_exit = bot.evaluate_signal("BTC-PERP.HYPERLIQUID", bars, cfg, position=pos_l, hold_sec=7200.0, live_mid=bars[-1])
        self.assertEqual(d_exit.action, "exit_long")
        self.assertEqual(d_exit.reason, "reversion_complete_exit")

    def test_drawdown_throttle_and_halt_latch_pending_exits(self) -> None:
        cfg = bot.BotConfig(commit8="abcd1234", symbols=("BTC-PERP.HYPERLIQUID",))
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        dd_t = bot.update_drawdown_state(persisted, 9_800.0, cfg, 1_767_000_000.0)
        self.assertEqual(dd_t["sizing_scale"], 0.5)
        self.assertFalse(dd_t["circuit_breaker_halted"])

        rt = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        bars = _make_mr_bars(95000.0, "long", step_4h=0.012, bounce_1h=0.005)
        rt.history["BTC-PERP.HYPERLIQUID"] = deque(bars, maxlen=128)
        mid = bars[-1] * 1.001
        t_now = bot.parse_iso_ts("2026-12-29T10:05:00Z")
        quotes = {"BTC-PERP.HYPERLIQUID": bot.MarketQuote("BTC-PERP.HYPERLIQUID", mid, mid * 0.9999, mid * 1.0001, t_now, 1e9, "hl", 0.0)}
        pos = {"BTC-PERP.HYPERLIQUID": bot.PositionInfo(qty=-0.03, qty_text="-0.03", entry_price=mid)}
        plan = bot.plan_cycle(rt, 9_600.0, 10_000.0, pos, quotes, t_now, window_open_equity=10_000.0)
        self.assertTrue(plan["drawdown_state"]["circuit_breaker_halted"])
        self.assertEqual(plan["signals"][0]["action"], "exit_short")
        self.assertEqual(persisted.pending_exits.get("BTC-PERP.HYPERLIQUID"), "circuit_breaker_halt")


if __name__ == "__main__":
    unittest.main()
