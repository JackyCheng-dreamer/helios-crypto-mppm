"""Offline unit test suite for predicted-crypto-week-02 Python bot and sandbox entrypoint."""

from __future__ import annotations

import io
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from email.message import Message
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
        # Higher gamma imposes a strictly steeper variance penalty.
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
        f_g3 = bot.compute_mppm_optimal_fraction(0.002, 0.0025, gamma=3.0, max_frac=0.09)
        f_g10 = bot.compute_mppm_optimal_fraction(0.002, 0.0025, gamma=10.0, max_frac=0.09)
        self.assertLess(f_g10, f_g3)
        f_high_vol = bot.compute_mppm_optimal_fraction(0.002, 0.0064, gamma=10.0, max_frac=0.09)
        self.assertLess(f_high_vol, f_g10)
        self.assertEqual(bot.compute_mppm_optimal_fraction(-0.001, 0.0025, gamma=10.0), 0.0)
        self.assertEqual(bot.compute_mppm_optimal_fraction(0.001, 0.0, gamma=10.0), 0.0)
        self.assertLessEqual(bot.compute_mppm_optimal_fraction(1.0, 0.0001, gamma=1.0, max_frac=0.50), 0.09)


class TestCryptoGuardAndTagging(unittest.TestCase):
    def test_crypto_symbol_allowlist(self) -> None:
        self.assertTrue(bot.is_allowed_crypto_symbol("BTC-USD"))
        self.assertTrue(bot.is_allowed_crypto_symbol("ETH-USD"))
        self.assertFalse(bot.is_allowed_crypto_symbol("BTC-PERP.HYPERLIQUID", allow_perps=False))
        self.assertTrue(bot.is_allowed_crypto_symbol("BTC-PERP.HYPERLIQUID", allow_perps=True))
        for bad in ("AAPL", "NVDA", "SPY", "EUR-USD", "GBP-USD", "XAU-USD", "USDT-USD", "AAPL-USD", "TSLA-PERP.HYPERLIQUID"):
            self.assertFalse(bot.is_allowed_crypto_symbol(bad, allow_perps=True), f"Expected {bad} refused")

    def test_filter_crypto_universe_dedupes_and_rejects(self) -> None:
        accepted, rejected = bot.filter_crypto_universe(["BTC-USD", "AAPL", "BTC-USD", "EUR-USD", "ETH-USD", "SOL-PERP.HYPERLIQUID"])
        self.assertEqual(accepted, ("BTC-USD", "ETH-USD"))
        self.assertEqual(rejected, ["AAPL", "EUR-USD", "SOL-PERP.HYPERLIQUID"])

    def test_assert_crypto_order_refuses_out_of_class_and_bad_tag(self) -> None:
        with self.assertRaises(bot.CryptoGuardError):
            bot.assert_crypto_order(
                {"asset_class": "equity", "symbol": "BTC-USD", "client_order_id": "mf1.deadbeef.1"}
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
                {"asset_class": "crypto", "symbol": "BTC-USD", "client_order_id": "bad-id"}
            )
        # Valid order passes silently.
        bot.assert_crypto_order(
            {"asset_class": "crypto", "symbol": "BTC-USD", "client_order_id": "mf1.deadbeef.42"}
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
            # Restart within the exact same second must keep increasing counter.
            s2 = bot.PersistedState.load(state_path, "abcdef12")
            id3 = s2.next_client_order_id(now_ts=t0, state_file=state_path)
            # Also handles clock jumping ahead.
            id4 = s2.next_client_order_id(now_ts=t0 + 50.0, state_file=state_path)
            self.assertTrue(all(bot.is_valid_order_tag(x) for x in (id1, id2, id3, id4)))
            seqs = [int(x.rsplit(".", 1)[1]) for x in (id1, id2, id3, id4)]
            self.assertEqual(seqs, sorted(seqs))
            self.assertEqual(len(set(seqs)), 4)


class TestQuoteGuardsAndExposureCaps(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="1234abcd")
        self.now = 1_767_000_000.0

    def test_quote_filters_spread_staleness_liquidity_and_jump(self) -> None:
        good = bot.MarketQuote("BTC-USD", mid=100_000.0, bid=99_950.0, ask=100_050.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        self.assertEqual(bot.validate_quote(good, self.now, self.cfg, prev_price=99_500.0), (True, "ok"))

        wide = bot.MarketQuote("BTC-USD", mid=100_000.0, bid=99_800.0, ask=100_200.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(wide, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("spread_too_wide:"))

        stale = bot.MarketQuote("BTC-USD", mid=100_000.0, bid=99_990.0, ask=100_010.0, timestamp=self.now - 180.0, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(stale, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("stale_quote:"))

        future = bot.MarketQuote("BTC-USD", mid=100_000.0, bid=99_990.0, ask=100_010.0, timestamp=self.now + 120.0, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(future, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("future_quote:"))

        illiquid = bot.MarketQuote("BTC-USD", mid=100_000.0, bid=99_990.0, ask=100_010.0, timestamp=self.now, volume_24h_usd=100_000.0)
        ok, reason = bot.validate_quote(illiquid, self.now, self.cfg)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("insufficient_liquidity:"))

        jump = bot.MarketQuote("BTC-USD", mid=130_000.0, bid=129_990.0, ask=130_010.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        ok, reason = bot.validate_quote(jump, self.now, self.cfg, prev_price=100_000.0)
        self.assertFalse(ok)
        self.assertTrue(reason.startswith("tick_jump_outlier:"))

        crossed = bot.MarketQuote("BTC-USD", mid=100_000.0, bid=100_050.0, ask=99_950.0, timestamp=self.now, volume_24h_usd=50_000_000.0)
        self.assertEqual(bot.validate_quote(crossed, self.now, self.cfg), (False, "invalid_price"))

    def test_sizing_and_gross_exposure_hard_caps(self) -> None:
        cfg = bot.BotConfig(commit8="1234abcd", max_asset_frac=0.50, max_gross_exposure=0.90)
        self.assertEqual(cfg.max_asset_frac, 0.09)
        self.assertEqual(cfg.max_gross_exposure, 0.35)

        capped = bot.cap_gross_exposure(
            {"BTC-USD": 0.20, "ETH-USD": 0.20, "SOL-USD": 0.20, "LINK-USD": 0.20, "AVAX-USD": 0.20},
            max_asset_frac=0.09,
            max_gross_exposure=0.35,
        )
        self.assertTrue(all(v <= 0.09 + 1e-12 for v in capped.values()))
        self.assertAlmostEqual(sum(abs(v) for v in capped.values()), 0.35, places=9)


class TestSignalsRiskAndExecution(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = bot.BotConfig(commit8="a1b2c3d4")
        self.now = 1_767_000_000.0

    def test_signal_warmup_entry_overextension_vol_filter_and_hysteresis(self) -> None:
        # Warmup holds flat.
        d_warm = bot.evaluate_signal("BTC-USD", [100.0] * 10, self.cfg)
        self.assertEqual(d_warm.action, "warmup")
        self.assertEqual(d_warm.target_frac, 0.0)

        # Steady uptrend enters long within cap.
        uptrend = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
        d_enter = bot.evaluate_signal("BTC-USD", uptrend, self.cfg)
        self.assertEqual(d_enter.action, "enter_long")
        self.assertGreater(d_enter.target_frac, 0.0)
        self.assertLessEqual(d_enter.target_frac, 0.09)

        # Sudden vertical spike triggers overextension filter.
        spiked = _make_trend_series(base=190.0, bars=27, drift=0.0003, amp=0.0003)
        spiked.append(spiked[-1] * 1.022)
        d_spike = bot.evaluate_signal("SOL-USD", spiked, self.cfg)
        self.assertEqual(d_spike.action, "hold_flat")
        self.assertEqual(d_spike.reason, "overextension_filter")

        # Extreme volatility regime blocks new entry.
        wild = [100.0 * math.exp(0.005 * (1 if i % 2 == 0 else -1) + 0.0006 * i) for i in range(28)]
        d_wild = bot.evaluate_signal("ETH-USD", wild, self.cfg)
        self.assertEqual(d_wild.action, "hold_flat")
        self.assertTrue(d_wild.reason.startswith("vol_regime_high:"))

        # Exit hysteresis holds while trend_z stays mildly positive, exits once <= exit_z.
        pos = bot.PositionInfo(qty=0.01, qty_text="0.01", entry_price=95000.0)
        mild = _make_trend_series(base=95000.0, bars=28, drift=0.00012, amp=0.0002)
        d_hold = bot.evaluate_signal("BTC-USD", mild, self.cfg, position=pos)
        self.assertEqual(d_hold.action, "hold_long")
        down = _make_trend_series(base=95000.0, bars=28, drift=-0.0004, amp=0.0002)
        d_exit = bot.evaluate_signal("BTC-USD", down, self.cfg, position=pos)
        self.assertEqual(d_exit.action, "exit_long")
        self.assertIn(d_exit.reason, ("trend_exit_hysteresis", "slow_trend_reversal"))

    def test_stop_loss_and_cooldown_controls(self) -> None:
        pos = bot.PositionInfo(qty=0.01, qty_text="0.01", entry_price=100_000.0)
        d_stop = bot.evaluate_signal("BTC-USD", [97_000.0] * 5, self.cfg, position=pos)
        self.assertEqual(d_stop.action, "exit_long")
        self.assertTrue(d_stop.reason.startswith("stop_loss:"))

        uptrend = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
        d_cd = bot.evaluate_signal("BTC-USD", uptrend, self.cfg, in_cooldown=True)
        self.assertEqual(d_cd.action, "hold_flat")
        self.assertEqual(d_cd.reason, "symbol_cooldown")

    def test_drawdown_throttle_and_circuit_breaker_flatten(self) -> None:
        persisted = bot.PersistedState(commit8="a1b2c3d4", peak_equity=10_000.0)
        dd_ok = bot.update_drawdown_state(persisted, 9_800.0, self.cfg, self.now)
        self.assertEqual(dd_ok["sizing_scale"], 1.0)
        self.assertFalse(dd_ok["circuit_breaker_halted"])

        dd_throttle = bot.update_drawdown_state(persisted, 9_600.0, self.cfg, self.now)
        self.assertEqual(dd_throttle["sizing_scale"], 0.5)
        self.assertFalse(dd_throttle["circuit_breaker_halted"])

        dd_halt = bot.update_drawdown_state(persisted, 9_350.0, self.cfg, self.now)
        self.assertEqual(dd_halt["sizing_scale"], 0.0)
        self.assertTrue(dd_halt["circuit_breaker_halted"])

        pos = bot.PositionInfo(qty=0.008, qty_text="0.008000", entry_price=95000.0)
        d_halt = bot.evaluate_signal("BTC-USD", [94000.0] * 3, self.cfg, position=pos, circuit_breaker_halted=True)
        self.assertEqual(d_halt.action, "exit_long")
        self.assertEqual(d_halt.reason, "circuit_breaker_halt")

    def test_run_step_mocked_execution_tags_and_persists(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-USD",), state_file=state_path)
            persisted = bot.PersistedState.load(state_path, cfg.commit8)
            runtime = bot.BotRuntime(cfg=cfg, api_key="test-key-not-real", persisted=persisted)

            series = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
            from collections import deque

            runtime.history["BTC-USD"] = deque(series[:-1], maxlen=128)
            runtime.priced_at["BTC-USD"] = self.now - cfg.poll_sec

            sent_orders: list[dict[str, object]] = []

            def fake_api(base_url: str, api_key: str, path: str, payload: dict[str, object] | None = None) -> dict[str, object]:
                if path == "/v1/account":
                    return {"equity": "10000.00", "buying_power": "10000.00"}
                if path == "/v1/positions":
                    return {"items": []}
                if path == "/v1/orders" and payload is not None:
                    sent_orders.append(payload)
                    return {"order": {"id": "ord_123", "status": "filled", "filled_qty": "0.008"}, "receipt": {"order_id": "ord_123"}}
                raise AssertionError(f"Unexpected path: {path}")

            def fake_quotes(symbols: object, now_ts: float | None = None) -> dict[str, bot.MarketQuote]:
                p = series[-1]
                return {"BTC-USD": bot.MarketQuote("BTC-USD", p, p * 0.9998, p * 1.0002, self.now, 100_000_000.0, "mock")}

            res = bot.run_step(runtime, now_ts=self.now, api_fn=fake_api, public_quote_fn=fake_quotes)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(len(sent_orders), 1)
            order = sent_orders[0]
            self.assertEqual(order["asset_class"], "crypto")
            self.assertEqual(order["symbol"], "BTC-USD")
            self.assertEqual(order["side"], "buy")
            self.assertTrue(bot.is_valid_order_tag(str(order["client_order_id"])))
            self.assertLessEqual(float(str(order["notional"])), 10_000.0 * 0.09)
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
        self.assertLessEqual(doc["max_asset_frac"], 0.09)
        self.assertLessEqual(doc["max_gross_exposure"], 0.35)
        self.assertLessEqual(doc["gross_target_exposure"], 0.35)
        self.assertTrue(doc["tagging"]["valid_format_all"])
        self.assertEqual(doc["tagging"]["tagged_share"], 1.0)
        for item in doc["planned_orders"]:
            self.assertEqual(item["order"]["asset_class"], "crypto")
            self.assertTrue(bot.is_valid_order_tag(item["order"]["client_order_id"]))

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
        for bad_qty in ("NaN", "Inf", "0", "-1", "abc"):
            with self.assertRaises(ValueError):
                bot.build_order_request("BTC-USD", "sell", "mf1.deadbeef.3", qty_text=bad_qty)

        positions = bot.parse_positions(
            {"items": [{"symbol": "BTC-USD", "qty": 1e-5}, {"symbol": "ETH-USD", "qty": "NaN"}]},
            {},
        )
        self.assertEqual(positions["BTC-USD"].qty_text, "0.00001")
        self.assertEqual(positions["ETH-USD"].qty, 0.0)
        self.assertEqual(positions["ETH-USD"].qty_text, "0")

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

    def test_plan_cycle_respects_unquoted_held_exposure_and_zero_bp(self) -> None:
        now = 1_767_000_000.0
        cfg = bot.BotConfig(commit8="cafe0123", symbols=("BTC-USD", "ETH-USD"), max_asset_frac=0.09, max_gross_exposure=0.10)
        persisted = bot.PersistedState(commit8=cfg.commit8, peak_equity=10_000.0)
        runtime = bot.BotRuntime(cfg=cfg, api_key="k", persisted=persisted)
        from collections import deque

        series = _make_trend_series(base=95000.0, bars=28, drift=0.00055, amp=0.0004)
        runtime.history["BTC-USD"] = deque(series[:-1], maxlen=128)
        runtime.priced_at["BTC-USD"] = now - cfg.poll_sec
        quotes = {"BTC-USD": bot.MarketQuote("BTC-USD", series[-1], series[-1] * 0.9999, series[-1] * 1.0001, now, 1e8, "mock")}
        positions = {"ETH-USD": bot.PositionInfo(qty=0.25, qty_text="0.25", entry_price=3600.0)}  # $900 = 9% of $10k
        plan = bot.plan_cycle(runtime, 10_000.0, 10_000.0, positions, quotes, now)
        # Only 1% ($100) room remains under the 10% gross cap -> BTC-USD capped <= 0.01.
        self.assertLessEqual(plan["gross_target_exposure"], 0.01 + 1e-6)
        zero_bp_plan = bot.plan_cycle(runtime, 10_000.0, 0.0, {}, quotes, now)
        self.assertEqual(zero_bp_plan["planned_orders"], [])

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

        # POST retries on 429, does NOT retry on 503 (ambiguous execution).
        post_calls = 0

        def fake_post_429(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal post_calls
            post_calls += 1
            if post_calls == 1:
                raise _http_error("https://api.predicted.gg/v1/orders", 429, retry_after="0")
            return _FakeHTTPResponse(b'{"order":{"id":"ord_1"}}')

        with patch.object(bot, "urlopen", side_effect=fake_post_429):
            res2 = bot.api_json("https://api.predicted.gg", "k", "/v1/orders", {"symbol": "BTC-USD"}, sleep_fn=lambda _: None)
        self.assertEqual(res2["order"]["id"], "ord_1")
        self.assertEqual(post_calls, 2)

        post_503_calls = 0

        def fake_post_503(req: object, timeout: int = 30) -> _FakeHTTPResponse:
            nonlocal post_503_calls
            post_503_calls += 1
            raise _http_error("https://api.predicted.gg/v1/orders", 503)

        with patch.object(bot, "urlopen", side_effect=fake_post_503):
            with self.assertRaises(RuntimeError):
                bot.api_json("https://api.predicted.gg", "k", "/v1/orders", {"symbol": "BTC-USD"}, sleep_fn=lambda _: None)
        self.assertEqual(post_503_calls, 1)

        with patch.object(bot, "urlopen", return_value=_FakeHTTPResponse(b"not-json")):
            with self.assertRaises(RuntimeError):
                bot.api_json("https://api.predicted.gg", "k", "/v1/account", sleep_fn=lambda _: None)

        # fetch_json sends User-Agent and retries 429.
        fq_calls = 0
        fq_ua: list[str] = []

        def fake_fetch(req: object, timeout: int = 15) -> _FakeHTTPResponse:
            nonlocal fq_calls
            fq_calls += 1
            fq_ua.append(req.get_header("User-agent"))  # type: ignore[attr-defined]
            if fq_calls == 1:
                raise _http_error("https://api.kraken.com/0/public/Ticker", 429, retry_after="0")
            return _FakeHTTPResponse(b'{"result":{"BTC/USD":{}}}')

        with patch.object(bot, "urlopen", side_effect=fake_fetch):
            doc = bot.fetch_json("https://api.kraken.com/0/public/Ticker", sleep_fn=lambda _: None)
        self.assertIn("result", doc)
        self.assertEqual(fq_calls, 2)
        self.assertTrue(all(ua == bot.USER_AGENT for ua in fq_ua))


if __name__ == "__main__":
    unittest.main()
