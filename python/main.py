"""Live crypto trading bot for predicted-crypto-week-02 (Python 3.13, stdlib only).

Designed for annualized MPPM(gamma=10) with strict risk discipline:
- Strict asset_class == "crypto" and liquid crypto symbol allowlist (out_of_class_fills == 0).
- 100% deterministic client_order_id tagging ("mf1.<commit8>.<n>") with monotonic counter
  persisted atomically across restarts.
- Dynamic quote fetching (Kraken public Ticker by default, or PRICE_FEED_URL / REFERENCE_PRICES /
  REFERENCE_PRICE) with spread, liquidity, staleness, and single-tick jump guards.
- Multi-horizon log-return trend signal with short-term overextension and volatility-regime filters.
- MPPM(gamma=10)-aware fractional sizing (per-asset cap <= 0.09, total gross exposure <= 0.35,
  spot/cash-safe by default to avoid liquidation/ruin floor -100.0).
- Trailing drawdown circuit breaker (soft throttle + hard flatten/halt), per-symbol cooldowns,
  stop-loss, exit hysteresis, window_fills pacing diagnostics, and side-effect-free --dry-run mode.

Uses real predicted.gg OpenAPI endpoints only: GET /v1/account, GET /v1/positions, POST /v1/orders.
predicted.gg serves no market quotes. Never commit API keys or state files holding live metadata.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

COMPETITION_SLUG = "predicted-crypto-week-02"
RACE_START_ISO = "2026-12-28T21:54:00Z"
RACE_END_ISO = "2027-01-04T21:54:00Z"
GENESIS_AFTER_ISO = "2026-12-26T18:30:00Z"
DEFAULT_BASE_URL = "https://api.predicted.gg"
USER_AGENT = "predicted-crypto-week-02-mppm-bot/1.0"

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
QTY_DECIMALS = 6
UNIT_MULTIPLIER = 1.0

MPPM_GAMMA_PRIMARY = 10.0
MPPM_GAMMA_SECONDARY = 3.0
PERIODS_PER_YEAR = 365.0
RUIN_FLOOR_MPPM = -100.0

HARD_MAX_ASSET_FRAC = 0.09
HARD_MAX_GROSS_EXPOSURE = 0.35
EXCHANGE_MAX_ORDER_FRAC = 0.25
MIN_WINDOW_FILLS = 10
MIN_TAGGED_SHARE = 0.80

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
CLIENT_ORDER_ID_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$")
DECIMAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
SPOT_SYMBOL_RE = re.compile(r"^([A-Z0-9]{2,12})-USD$")
PERP_SYMBOL_RE = re.compile(r"^([A-Z0-9]{2,12})-PERP\.HYPERLIQUID$")
RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
HTTP_MAX_RETRIES = 3
HTTP_MAX_RETRY_DELAY_SEC = 10.0

DEFAULT_SYMBOLS: tuple[str, ...] = ("BTC-USD", "ETH-USD", "SOL-USD", "LINK-USD")

ALLOWED_CRYPTO_BASES: frozenset[str] = frozenset(
    {
        "BTC",
        "ETH",
        "SOL",
        "LINK",
        "AVAX",
        "LTC",
        "XRP",
        "ADA",
        "DOT",
        "UNI",
        "AAVE",
        "ARB",
        "OP",
        "SUI",
        "BCH",
        "XLM",
        "ATOM",
        "NEAR",
        "FIL",
        "APT",
        "SEI",
        "TIA",
        "INJ",
        "RENDER",
        "FET",
        "TRX",
        "HBAR",
    }
)

DISALLOWED_NON_CRYPTO_BASES: frozenset[str] = frozenset(
    {
        "USD",
        "USDT",
        "USDC",
        "DAI",
        "FDUSD",
        "PYUSD",
        "EUR",
        "GBP",
        "JPY",
        "CHF",
        "AUD",
        "NZD",
        "CAD",
        "CNY",
        "HKD",
        "SGD",
        "KRW",
        "TRY",
        "MXN",
        "ZAR",
        "XAU",
        "XAG",
        "WTI",
        "BRENT",
        "AAPL",
        "MSFT",
        "NVDA",
        "TSLA",
        "AMZN",
        "GOOG",
        "GOOGL",
        "META",
        "SPY",
        "QQQ",
        "IWM",
    }
)


class CryptoGuardError(ValueError):
    """Raised when an order violates asset_class == 'crypto' or symbol allowlist rules."""


class TaggingError(ValueError):
    """Raised when commit8 or client_order_id violates repo-to-tape tagging format."""


def parse_iso_ts(value: str) -> float:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


RACE_START_TS = parse_iso_ts(RACE_START_ISO)
RACE_END_TS = parse_iso_ts(RACE_END_ISO)


def utc_now_iso(ts: float | None = None) -> str:
    t = time.time() if ts is None else ts
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def is_perp_symbol(symbol: str) -> bool:
    return bool(PERP_SYMBOL_RE.fullmatch(symbol.strip()))


def is_spot_symbol(symbol: str) -> bool:
    return bool(SPOT_SYMBOL_RE.fullmatch(symbol.strip()))


def is_allowed_crypto_symbol(symbol: str, allow_perps: bool = False) -> bool:
    sym = symbol.strip()
    spot_match = SPOT_SYMBOL_RE.fullmatch(sym)
    if spot_match:
        base = spot_match.group(1)
        return base in ALLOWED_CRYPTO_BASES and base not in DISALLOWED_NON_CRYPTO_BASES
    perp_match = PERP_SYMBOL_RE.fullmatch(sym)
    if perp_match:
        if not allow_perps:
            return False
        base = perp_match.group(1)
        return base in ALLOWED_CRYPTO_BASES and base not in DISALLOWED_NON_CRYPTO_BASES
    return False


def assert_crypto_order(order_request: Mapping[str, Any], allow_perps: bool = False) -> None:
    asset_class = order_request.get("asset_class")
    if asset_class != ASSET_CLASS:
        raise CryptoGuardError(f"Refusing non-crypto asset_class={asset_class!r}; expected {ASSET_CLASS!r}")
    symbol = str(order_request.get("symbol", "")).strip()
    if not is_allowed_crypto_symbol(symbol, allow_perps=allow_perps):
        raise CryptoGuardError(f"Refusing disallowed or non-crypto symbol={symbol!r} (allow_perps={allow_perps})")
    cid = str(order_request.get("client_order_id", ""))
    if not CLIENT_ORDER_ID_RE.fullmatch(cid):
        raise TaggingError(f"Invalid client_order_id={cid!r}; expected mf1.<commit8>.<n>")


def validate_commit8(commit8: str) -> str:
    cleaned = commit8.strip().lower()
    if not COMMIT8_RE.fullmatch(cleaned):
        raise TaggingError("RACE_COMMIT8 must be exactly 8 lowercase hex characters from your submitted commit SHA")
    return cleaned


def is_valid_order_tag(client_order_id: str) -> bool:
    return bool(CLIENT_ORDER_ID_RE.fullmatch(client_order_id))


def floor_qty(qty: float, decimals: int = QTY_DECIMALS) -> str:
    if not math.isfinite(qty) or qty <= 0.0:
        return f"{0.0:.{decimals}f}"
    scale = 10**decimals
    return f"{math.floor(qty * scale + 1e-12) / scale:.{decimals}f}"


def floor_usd(amount: float) -> float:
    """Round USD notional down to cents so buy orders never round above caps."""
    if not math.isfinite(amount) or amount <= 0.0:
        return 0.0
    return math.floor(amount * 100.0 + 1e-9) / 100.0


def normalize_decimal_str(raw: Any) -> str:
    """Convert a numeric or string quantity to a plain non-scientific decimal string, or '0'."""
    if raw is None or isinstance(raw, bool):
        return "0"
    text = str(raw).strip()
    if not text:
        return "0"
    if DECIMAL_RE.fullmatch(text):
        try:
            d = Decimal(text)
        except InvalidOperation:
            return "0"
        return text if d > 0 else "0"
    try:
        d = Decimal(text)
    except InvalidOperation:
        return "0"
    if not d.is_finite() or d <= 0:
        return "0"
    plain = format(d, "f")
    if "." in plain:
        plain = plain.rstrip("0").rstrip(".")
    return plain if DECIMAL_RE.fullmatch(plain) and Decimal(plain) > 0 else "0"


def compute_mppm(
    daily_returns: Sequence[float],
    rf_returns: Sequence[float] | None = None,
    gamma: float = MPPM_GAMMA_PRIMARY,
    periods_per_year: float = PERIODS_PER_YEAR,
    liquidations: int = 0,
    close_equities: Sequence[float] | None = None,
) -> float:
    """Compute annualized Manipulation-Proof Performance Measure (Goetzmann et al. 2007).

    Returns -100.0 explicitly on liquidation or ruin split (1 + r_t <= 0 or close_equity <= 0).
    Uses log-sum-exp for numerical stability at high gamma.
    """
    if liquidations > 0:
        return RUIN_FLOOR_MPPM
    if close_equities is not None:
        for eq in close_equities:
            if not math.isfinite(eq) or eq <= 0.0:
                return RUIN_FLOOR_MPPM
    n = len(daily_returns)
    if n == 0:
        return 0.0
    if rf_returns is None:
        rfs = [0.0] * n
    else:
        if len(rf_returns) != n:
            raise ValueError("rf_returns length must match daily_returns length")
        rfs = list(rf_returns)

    log_excess: list[float] = []
    for r, rf in zip(daily_returns, rfs):
        if not math.isfinite(r) or not math.isfinite(rf):
            return RUIN_FLOOR_MPPM
        gross = 1.0 + r
        gross_rf = 1.0 + rf
        if gross <= 0.0 or gross_rf <= 0.0:
            return RUIN_FLOOR_MPPM
        log_excess.append(math.log(gross) - math.log(gross_rf))

    if abs(gamma - 1.0) < 1e-12:
        return periods_per_year * (sum(log_excess) / float(n))

    one_minus_gamma = 1.0 - gamma
    log_terms = [one_minus_gamma * le for le in log_excess]
    max_term = max(log_terms)
    log_sum = max_term + math.log(sum(math.exp(term - max_term) for term in log_terms))
    log_mean = log_sum - math.log(float(n))
    return (periods_per_year / one_minus_gamma) * log_mean


def compute_max_drawdown(equity_curve: Sequence[float]) -> float:
    if not equity_curve:
        return 0.0
    peak = 0.0
    max_dd = 0.0
    for eq in equity_curve:
        if not math.isfinite(eq) or eq <= 0.0:
            return 1.0
        if eq > peak:
            peak = eq
        if peak > 0.0:
            dd = (peak - eq) / peak
            if dd > max_dd:
                max_dd = dd
    return min(1.0, max(0.0, max_dd))


def compute_mppm_optimal_fraction(
    expected_return: float,
    variance: float,
    gamma: float = MPPM_GAMMA_PRIMARY,
    shrinkage: float = 0.5,
    max_frac: float = 0.08,
) -> float:
    """Fractional CRRA/MPPM sizing: shrinkage * mu / (gamma * var), capped at <= HARD_MAX_ASSET_FRAC."""
    if not all(math.isfinite(x) for x in (expected_return, variance, gamma, shrinkage, max_frac)):
        return 0.0
    cap = min(HARD_MAX_ASSET_FRAC, max(0.0, max_frac))
    if expected_return <= 0.0 or variance <= 0.0 or gamma <= 0.0 or shrinkage <= 0.0:
        return 0.0
    denom = gamma * variance
    if not math.isfinite(denom) or denom <= 0.0:
        return 0.0
    raw = shrinkage * (expected_return / denom)
    if not math.isfinite(raw):
        return 0.0
    return min(cap, max(0.0, raw))


def evaluate_fill_pacing(
    window_fills: int,
    now_ts: float,
    race_start_ts: float = RACE_START_TS,
    race_end_ts: float = RACE_END_TS,
    min_fills: int = MIN_WINDOW_FILLS,
) -> dict[str, Any]:
    total_sec = max(1.0, race_end_ts - race_start_ts)
    fills = max(0, int(window_fills))
    needed = max(0, min_fills - fills)
    if fills >= min_fills:
        status = "met"
        elapsed_frac = min(1.0, max(0.0, (now_ts - race_start_ts) / total_sec))
        expected = float(min_fills) * elapsed_frac
        remaining_hours = max(0.0, (race_end_ts - now_ts) / 3600.0)
    elif now_ts < race_start_ts:
        status = "before_window"
        elapsed_frac = 0.0
        expected = 0.0
        remaining_hours = (race_end_ts - race_start_ts) / 3600.0
    elif now_ts >= race_end_ts:
        status = "after_window_missed"
        elapsed_frac = 1.0
        expected = float(min_fills)
        remaining_hours = 0.0
    else:
        elapsed_frac = (now_ts - race_start_ts) / total_sec
        expected = float(min_fills) * elapsed_frac
        remaining_hours = (race_end_ts - now_ts) / 3600.0
        if (elapsed_frac >= 0.14 and fills < 0.8 * expected) or (remaining_hours <= 24.0 and needed > 0):
            status = "behind_pace"
        else:
            status = "on_pace"
    return {
        "window_fills": fills,
        "min_fills": min_fills,
        "fills_needed": needed,
        "elapsed_frac": round(elapsed_frac, 4),
        "expected_fills_at_pace": round(expected, 2),
        "remaining_hours": round(remaining_hours, 2),
        "status": status,
    }


@dataclass(frozen=True)
class BotConfig:
    base_url: str = DEFAULT_BASE_URL
    commit8: str = "00000000"
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS
    poll_sec: int = 60
    gamma: float = MPPM_GAMMA_PRIMARY
    max_asset_frac: float = 0.08
    max_gross_exposure: float = 0.32
    allow_perps: bool = False
    min_trade_usd: float = 10.0
    rebalance_band_frac: float = 0.01
    # Signal horizons (bars) and thresholds
    fast_window: int = 4
    mid_window: int = 12
    slow_window: int = 24
    entry_z: float = 0.90
    exit_z: float = 0.0
    min_trend_return: float = 0.0020
    max_stretch_z: float = 2.50
    max_bar_z: float = 3.00
    min_overext_stretch: float = 0.015
    min_overext_bar_ret: float = 0.006
    max_daily_vol: float = 0.15
    min_daily_vol: float = 0.015
    sizing_shrinkage: float = 0.50
    # Quote quality guards
    max_spread_bps: float = 25.0
    max_quote_age_sec: float = 120.0
    min_volume_24h_usd: float = 5_000_000.0
    max_tick_jump: float = 0.20
    # Risk controls
    stop_loss_pct: float = 0.025
    cooldown_sec: float = 1800.0
    stop_loss_cooldown_sec: float = 3600.0
    drawdown_throttle_pct: float = 0.035
    max_drawdown_halt: float = 0.06
    # Feed & persistence
    price_feed_url: str = ""
    reference_prices: dict[str, float] = field(default_factory=dict)
    reference_price: float | None = None
    use_public_prices: bool = True
    state_file: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "commit8", validate_commit8(self.commit8))
        object.__setattr__(self, "poll_sec", max(10, int(self.poll_sec)))
        if not math.isfinite(self.gamma) or self.gamma <= 0.0:
            raise ValueError("gamma must be a positive finite number")
        if not math.isfinite(self.max_asset_frac) or not math.isfinite(self.max_gross_exposure):
            raise ValueError("max_asset_frac and max_gross_exposure must be finite numbers")
        object.__setattr__(self, "max_asset_frac", min(HARD_MAX_ASSET_FRAC, max(0.01, float(self.max_asset_frac))))
        object.__setattr__(
            self,
            "max_gross_exposure",
            min(HARD_MAX_GROSS_EXPOSURE, max(0.01, float(self.max_gross_exposure))),
        )
        if self.fast_window < 2 or self.mid_window <= self.fast_window or self.slow_window <= self.mid_window:
            raise ValueError("Require 2 <= fast_window < mid_window < slow_window")


@dataclass(frozen=True)
class MarketQuote:
    symbol: str
    mid: float
    bid: float
    ask: float
    timestamp: float
    volume_24h_usd: float | None = None
    source: str = "unknown"

    @property
    def spread_bps(self) -> float:
        if self.mid <= 0.0:
            return float("inf")
        return ((self.ask - self.bid) / self.mid) * 10_000.0


@dataclass(frozen=True)
class PositionInfo:
    qty: float = 0.0
    qty_text: str = "0"
    entry_price: float | None = None


@dataclass(frozen=True)
class SignalDecision:
    symbol: str
    action: str
    reason: str
    target_frac: float
    trend_z: float | None = None
    ret_fast: float | None = None
    ret_mid: float | None = None
    ret_slow: float | None = None
    sigma_daily: float | None = None
    stretch_z: float | None = None
    last_bar_z: float | None = None
    pnl_pct: float | None = None


def validate_quote(
    quote_obj: MarketQuote,
    now_ts: float,
    cfg: BotConfig,
    prev_price: float | None = None,
) -> tuple[bool, str]:
    if not is_allowed_crypto_symbol(quote_obj.symbol, allow_perps=cfg.allow_perps):
        return False, "symbol_not_allowed_crypto"
    if not (
        math.isfinite(quote_obj.mid)
        and math.isfinite(quote_obj.bid)
        and math.isfinite(quote_obj.ask)
        and quote_obj.mid > 0.0
        and quote_obj.bid > 0.0
        and quote_obj.ask > 0.0
        and quote_obj.ask >= quote_obj.bid
    ):
        return False, "invalid_price"
    age = now_ts - quote_obj.timestamp
    if not math.isfinite(age):
        return False, "invalid_timestamp"
    if age > cfg.max_quote_age_sec:
        return False, f"stale_quote:{age:.1f}s"
    if age < -60.0:
        return False, f"future_quote:{age:.1f}s"
    if quote_obj.spread_bps > cfg.max_spread_bps:
        return False, f"spread_too_wide:{quote_obj.spread_bps:.2f}bps"
    if quote_obj.volume_24h_usd is not None:
        if not math.isfinite(quote_obj.volume_24h_usd) or quote_obj.volume_24h_usd < cfg.min_volume_24h_usd:
            return False, f"insufficient_liquidity:{quote_obj.volume_24h_usd:.0f}"
    if prev_price is not None and math.isfinite(prev_price) and prev_price > 0.0:
        jump = abs(math.log(quote_obj.mid / prev_price))
        if jump > cfg.max_tick_jump:
            return False, f"tick_jump_outlier:{jump:.4f}"
    return True, "ok"


def _sample_std(values: Sequence[float]) -> float:
    n = len(values)
    if n < 2:
        return 0.0
    mean = sum(values) / float(n)
    var = sum((x - mean) ** 2 for x in values) / float(n - 1)
    return math.sqrt(max(0.0, var))


def evaluate_signal(
    symbol: str,
    closes: Sequence[float],
    cfg: BotConfig,
    position: PositionInfo | None = None,
    in_cooldown: bool = False,
    circuit_breaker_halted: bool = False,
    drawdown_scale: float = 1.0,
) -> SignalDecision:
    pos = position if position is not None else PositionInfo()
    has_long = pos.qty > 0.0
    current_price = closes[-1] if closes else 0.0

    # Safety exits run even during warmup if a position is already held.
    pnl_pct: float | None = None
    if (
        has_long
        and pos.entry_price is not None
        and math.isfinite(pos.entry_price)
        and pos.entry_price > 0.0
        and math.isfinite(current_price)
        and current_price > 0.0
    ):
        pnl_pct = (current_price - pos.entry_price) / pos.entry_price

    if circuit_breaker_halted:
        if has_long:
            return SignalDecision(
                symbol=symbol,
                action="exit_long",
                reason="circuit_breaker_halt",
                target_frac=0.0,
                pnl_pct=pnl_pct,
            )
        return SignalDecision(
            symbol=symbol,
            action="hold_flat",
            reason="circuit_breaker_halt",
            target_frac=0.0,
            pnl_pct=pnl_pct,
        )

    if has_long and pnl_pct is not None and pnl_pct <= -cfg.stop_loss_pct:
        return SignalDecision(
            symbol=symbol,
            action="exit_long",
            reason=f"stop_loss:{pnl_pct:.4f}",
            target_frac=0.0,
            pnl_pct=pnl_pct,
        )

    min_bars = cfg.slow_window + 1
    if len(closes) < min_bars:
        return SignalDecision(
            symbol=symbol,
            action="hold_long" if has_long else "warmup",
            reason=f"insufficient_bars:{len(closes)}/{min_bars}",
            target_frac=-1.0 if has_long else 0.0,
            pnl_pct=pnl_pct,
        )

    recent = list(closes[-min_bars:])
    if any((not math.isfinite(p) or p <= 0.0) for p in recent):
        return SignalDecision(
            symbol=symbol,
            action="hold_long" if has_long else "hold_flat",
            reason="invalid_history",
            target_frac=-1.0 if has_long else 0.0,
            pnl_pct=pnl_pct,
        )

    log_rets = [math.log(recent[i] / recent[i - 1]) for i in range(1, len(recent))]
    sigma_bar = max(_sample_std(log_rets), 1e-4)
    baseline_sigma = max(_sample_std(log_rets[:-1]), 1e-4) if len(log_rets) >= 3 else sigma_bar
    bars_per_day = 86_400.0 / float(cfg.poll_sec)
    sigma_daily = sigma_bar * math.sqrt(bars_per_day)

    ret_fast = math.log(recent[-1] / recent[-1 - cfg.fast_window])
    ret_mid = math.log(recent[-1] / recent[-1 - cfg.mid_window])
    ret_slow = math.log(recent[-1] / recent[-1 - cfg.slow_window])

    z_fast = ret_fast / (sigma_bar * math.sqrt(float(cfg.fast_window)))
    z_mid = ret_mid / (sigma_bar * math.sqrt(float(cfg.mid_window)))
    z_slow = ret_slow / (sigma_bar * math.sqrt(float(cfg.slow_window)))
    trend_z = 0.25 * z_fast + 0.40 * z_mid + 0.35 * z_slow

    sma_slow = sum(recent[-cfg.slow_window:]) / float(cfg.slow_window)
    log_stretch = math.log(recent[-1] / sma_slow)
    stretch_z = log_stretch / (baseline_sigma * math.sqrt(float(cfg.slow_window)))
    last_bar_z = log_rets[-1] / baseline_sigma

    if has_long:
        if trend_z <= cfg.exit_z:
            return SignalDecision(
                symbol=symbol,
                action="exit_long",
                reason="trend_exit_hysteresis",
                target_frac=0.0,
                trend_z=trend_z,
                ret_fast=ret_fast,
                ret_mid=ret_mid,
                ret_slow=ret_slow,
                sigma_daily=sigma_daily,
                stretch_z=stretch_z,
                last_bar_z=last_bar_z,
                pnl_pct=pnl_pct,
            )
        if ret_slow < -cfg.min_trend_return:
            return SignalDecision(
                symbol=symbol,
                action="exit_long",
                reason="slow_trend_reversal",
                target_frac=0.0,
                trend_z=trend_z,
                ret_fast=ret_fast,
                ret_mid=ret_mid,
                ret_slow=ret_slow,
                sigma_daily=sigma_daily,
                stretch_z=stretch_z,
                last_bar_z=last_bar_z,
                pnl_pct=pnl_pct,
            )
        # Compute refreshed volatility-adjusted target while remaining long.
        eff_sigma = max(sigma_daily, cfg.min_daily_vol)
        sharpe_daily = min(0.25, max(0.05, 0.08 * trend_z))
        mu_daily = sharpe_daily * eff_sigma
        target_frac = (
            compute_mppm_optimal_fraction(
                expected_return=mu_daily,
                variance=eff_sigma**2,
                gamma=cfg.gamma,
                shrinkage=cfg.sizing_shrinkage,
                max_frac=cfg.max_asset_frac,
            )
            * max(0.0, min(1.0, drawdown_scale))
        )
        return SignalDecision(
            symbol=symbol,
            action="hold_long",
            reason="trend_intact",
            target_frac=target_frac,
            trend_z=trend_z,
            ret_fast=ret_fast,
            ret_mid=ret_mid,
            ret_slow=ret_slow,
            sigma_daily=sigma_daily,
            stretch_z=stretch_z,
            last_bar_z=last_bar_z,
            pnl_pct=pnl_pct,
        )

    # Flat: evaluate entry gates strictly.
    if in_cooldown:
        return SignalDecision(
            symbol=symbol,
            action="hold_flat",
            reason="symbol_cooldown",
            target_frac=0.0,
            trend_z=trend_z,
            ret_fast=ret_fast,
            ret_mid=ret_mid,
            ret_slow=ret_slow,
            sigma_daily=sigma_daily,
            stretch_z=stretch_z,
            last_bar_z=last_bar_z,
        )
    is_stretched = stretch_z > cfg.max_stretch_z and log_stretch > cfg.min_overext_stretch
    is_bar_spike = last_bar_z > cfg.max_bar_z and log_rets[-1] > cfg.min_overext_bar_ret
    if is_stretched or is_bar_spike:
        return SignalDecision(
            symbol=symbol,
            action="hold_flat",
            reason="overextension_filter",
            target_frac=0.0,
            trend_z=trend_z,
            ret_fast=ret_fast,
            ret_mid=ret_mid,
            ret_slow=ret_slow,
            sigma_daily=sigma_daily,
            stretch_z=stretch_z,
            last_bar_z=last_bar_z,
        )
    if sigma_daily > cfg.max_daily_vol:
        return SignalDecision(
            symbol=symbol,
            action="hold_flat",
            reason=f"vol_regime_high:{sigma_daily:.4f}",
            target_frac=0.0,
            trend_z=trend_z,
            ret_fast=ret_fast,
            ret_mid=ret_mid,
            ret_slow=ret_slow,
            sigma_daily=sigma_daily,
            stretch_z=stretch_z,
            last_bar_z=last_bar_z,
        )
    if trend_z >= cfg.entry_z and ret_mid > cfg.min_trend_return and ret_slow > 0.0:
        eff_sigma = max(sigma_daily, cfg.min_daily_vol)
        sharpe_daily = min(0.25, max(0.0, 0.08 * trend_z))
        mu_daily = sharpe_daily * eff_sigma
        target_frac = (
            compute_mppm_optimal_fraction(
                expected_return=mu_daily,
                variance=eff_sigma**2,
                gamma=cfg.gamma,
                shrinkage=cfg.sizing_shrinkage,
                max_frac=cfg.max_asset_frac,
            )
            * max(0.0, min(1.0, drawdown_scale))
        )
        if target_frac > 0.0:
            return SignalDecision(
                symbol=symbol,
                action="enter_long",
                reason="multi_horizon_trend",
                target_frac=target_frac,
                trend_z=trend_z,
                ret_fast=ret_fast,
                ret_mid=ret_mid,
                ret_slow=ret_slow,
                sigma_daily=sigma_daily,
                stretch_z=stretch_z,
                last_bar_z=last_bar_z,
            )

    return SignalDecision(
        symbol=symbol,
        action="hold_flat",
        reason="below_entry_threshold",
        target_frac=0.0,
        trend_z=trend_z,
        ret_fast=ret_fast,
        ret_mid=ret_mid,
        ret_slow=ret_slow,
        sigma_daily=sigma_daily,
        stretch_z=stretch_z,
        last_bar_z=last_bar_z,
    )


def cap_gross_exposure(target_fracs: Mapping[str, float], max_asset_frac: float, max_gross_exposure: float) -> dict[str, float]:
    """Scale positive/signed target fractions so each <= max_asset_frac and sum(abs) <= max_gross_exposure."""
    asset_cap = min(HARD_MAX_ASSET_FRAC, max(0.0, max_asset_frac))
    gross_cap = min(HARD_MAX_GROSS_EXPOSURE, max(0.0, max_gross_exposure))
    clipped: dict[str, float] = {}
    for sym, val in target_fracs.items():
        if not math.isfinite(val) or val == 0.0:
            clipped[sym] = 0.0
        else:
            clipped[sym] = max(-asset_cap, min(asset_cap, val))
    gross = sum(abs(v) for v in clipped.values())
    if gross > gross_cap and gross > 0.0:
        scale = gross_cap / gross
        return {sym: v * scale for sym, v in clipped.items()}
    return clipped


@dataclass
class PersistedState:
    commit8: str
    last_seq: int = 0
    peak_equity: float = 0.0
    peak_equity_ts: float = 0.0
    circuit_breaker_halted: bool = False
    circuit_breaker_reason: str = ""
    cooldowns: dict[str, float] = field(default_factory=dict)
    entry_prices: dict[str, float] = field(default_factory=dict)
    orders_submitted: int = 0
    orders_tagged: int = 0
    window_fills_seen: int = 0

    def to_dict(self, now_ts: float | None = None) -> dict[str, Any]:
        return {
            "version": 1,
            "commit8": self.commit8,
            "last_seq": self.last_seq,
            "peak_equity": self.peak_equity,
            "peak_equity_ts": self.peak_equity_ts,
            "circuit_breaker_halted": self.circuit_breaker_halted,
            "circuit_breaker_reason": self.circuit_breaker_reason,
            "cooldowns": dict(self.cooldowns),
            "entry_prices": dict(self.entry_prices),
            "orders_submitted": self.orders_submitted,
            "orders_tagged": self.orders_tagged,
            "window_fills_seen": self.window_fills_seen,
            "updated_at": utc_now_iso(now_ts),
        }

    @classmethod
    def load(cls, path: Path | None, commit8: str) -> PersistedState:
        clean_commit8 = validate_commit8(commit8)
        if path is None or not path.exists():
            return cls(commit8=clean_commit8)
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return cls(commit8=clean_commit8)
        return cls(
            commit8=clean_commit8,
            last_seq=max(0, int(raw.get("last_seq") or 0)),
            peak_equity=max(0.0, float(raw.get("peak_equity") or 0.0)),
            peak_equity_ts=max(0.0, float(raw.get("peak_equity_ts") or 0.0)),
            circuit_breaker_halted=bool(raw.get("circuit_breaker_halted") or False),
            circuit_breaker_reason=str(raw.get("circuit_breaker_reason") or ""),
            cooldowns={str(k): float(v) for k, v in (raw.get("cooldowns") or {}).items() if math.isfinite(float(v))},
            entry_prices={
                str(k): float(v)
                for k, v in (raw.get("entry_prices") or {}).items()
                if math.isfinite(float(v)) and float(v) > 0.0
            },
            orders_submitted=max(0, int(raw.get("orders_submitted") or 0)),
            orders_tagged=max(0, int(raw.get("orders_tagged") or 0)),
            window_fills_seen=max(0, int(raw.get("window_fills_seen") or 0)),
        )

    def save(self, path: Path | None, now_ts: float | None = None) -> None:
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}")
        payload = json.dumps(self.to_dict(now_ts), indent=2, sort_keys=True) + "\n"
        with tmp.open("w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)

    def next_client_order_id(self, now_ts: float | None = None, state_file: Path | None = None) -> str:
        t = time.time() if now_ts is None else now_ts
        floor_seq = max(self.last_seq, int(t))
        self.last_seq = floor_seq + 1
        cid = f"mf1.{self.commit8}.{self.last_seq}"
        if not is_valid_order_tag(cid):
            raise TaggingError(f"Generated invalid client_order_id: {cid}")
        if state_file is not None:
            self.save(state_file, now_ts=t)
        return cid

    def record_order_attempt(self, client_order_id: str, state_file: Path | None = None, now_ts: float | None = None) -> None:
        self.orders_submitted += 1
        if is_valid_order_tag(client_order_id):
            self.orders_tagged += 1
        if state_file is not None:
            self.save(state_file, now_ts=now_ts)

    @property
    def tagged_share(self) -> float:
        if self.orders_submitted <= 0:
            return 1.0
        return float(self.orders_tagged) / float(self.orders_submitted)


@dataclass
class BotRuntime:
    cfg: BotConfig
    api_key: str
    persisted: PersistedState
    history: dict[str, deque[float]] = field(default_factory=dict)
    priced_at: dict[str, float] = field(default_factory=dict)


def required_env(*names: str) -> str:
    for name in names:
        val = os.environ.get(name, "").strip()
        if val:
            return val
    raise RuntimeError(f"Missing required environment variable: {' or '.join(names)}")


def parse_reference_prices(raw: str | None = None) -> dict[str, float]:
    out: dict[str, float] = {}
    text = (os.environ.get("REFERENCE_PRICES", "") if raw is None else raw).strip()
    if not text:
        return out
    if text.startswith("{"):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            for key, val in parsed.items():
                num = float(val)
                if math.isfinite(num) and num > 0.0:
                    out[str(key).strip()] = num
        return out
    for pair in text.split(","):
        if "=" not in pair:
            continue
        sym, val = pair.split("=", 1)
        num = float(val.strip())
        if sym.strip() and math.isfinite(num) and num > 0.0:
            out[sym.strip()] = num
    return out


def filter_crypto_universe(symbols: Sequence[str], allow_perps: bool = False) -> tuple[tuple[str, ...], list[str]]:
    accepted: list[str] = []
    rejected: list[str] = []
    seen: set[str] = set()
    for raw in symbols:
        sym = raw.strip()
        if not sym or sym in seen:
            continue
        seen.add(sym)
        if is_allowed_crypto_symbol(sym, allow_perps=allow_perps):
            accepted.append(sym)
        else:
            rejected.append(sym)
    return tuple(accepted), rejected


def _retry_delay_sec(headers: Any, attempt: int) -> float:
    retry_after = headers.get("Retry-After") if headers is not None else None
    if retry_after is not None:
        try:
            delay = float(str(retry_after).strip())
            if math.isfinite(delay) and delay >= 0.0:
                return min(HTTP_MAX_RETRY_DELAY_SEC, delay)
        except ValueError:
            pass
    return min(HTTP_MAX_RETRY_DELAY_SEC, 0.5 * (2**attempt))


def api_json(
    base_url: str,
    api_key: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    max_retries: int = HTTP_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    url = f"{base_url.rstrip('/')}{path}"
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    method = "GET" if payload is None else "POST"
    # Retry idempotent GETs on 429/5xx/network errors; retry POST only on 429 (rejected pre-execution).
    retry_codes = RETRYABLE_HTTP_CODES if method == "GET" else frozenset({429})
    req = Request(
        url,
        data=data,
        method=method,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )
    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        try:
            with urlopen(req, timeout=30) as resp:
                raw_text = resp.read().decode("utf-8")
            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Invalid JSON from {path}: {raw_text[:200]}") from exc
            if not isinstance(parsed, dict):
                raise RuntimeError(f"Unexpected JSON type from {path}: expected object")
            return parsed
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            if exc.code in retry_codes and attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(exc.headers, attempt))
                continue
            raise RuntimeError(f"HTTP {exc.code} {path}: {body[:400]}") from exc
        except (URLError, TimeoutError) as exc:
            if method == "GET" and attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(None, attempt))
                continue
            raise RuntimeError(f"Network error {path}: {exc}") from exc
    raise RuntimeError(f"Exhausted retries for {path}")


def fetch_json(
    url: str,
    *,
    max_retries: int = HTTP_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    req = Request(url, headers=headers)
    attempts = max(1, max_retries + 1)
    for attempt in range(attempts):
        try:
            with urlopen(req, timeout=15) as resp:
                raw_text = resp.read().decode("utf-8")
            try:
                return json.loads(raw_text)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Invalid JSON from {url}: {raw_text[:200]}") from exc
        except HTTPError as exc:
            if exc.code in RETRYABLE_HTTP_CODES and attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(exc.headers, attempt))
                continue
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {url}: {body[:400]}") from exc
        except (URLError, TimeoutError) as exc:
            if attempt < attempts - 1:
                sleep_fn(_retry_delay_sec(None, attempt))
                continue
            raise RuntimeError(f"Network error {url}: {exc}") from exc
    raise RuntimeError(f"Exhausted retries for {url}")


def fetch_kraken_quotes(symbols: Sequence[str], now_ts: float | None = None) -> dict[str, MarketQuote]:
    ts = time.time() if now_ts is None else now_ts
    coins = [s for s in symbols if is_spot_symbol(s) and is_allowed_crypto_symbol(s, allow_perps=False)]
    quotes: dict[str, MarketQuote] = {}
    if not coins:
        return quotes
    query = ",".join(s.replace("-", "/") for s in coins)
    doc = fetch_json(f"https://api.kraken.com/0/public/Ticker?assetVersion=1&pair={query}")
    result = doc.get("result") if isinstance(doc, dict) else None
    if not isinstance(result, dict) or not result:
        errs = ", ".join(doc.get("error") or []) if isinstance(doc, dict) else "invalid response"
        raise RuntimeError(f"Kraken ticker failed: {errs or 'no result'}")
    for symbol in coins:
        ticker = result.get(symbol.replace("-", "/"))
        if not isinstance(ticker, dict):
            continue
        try:
            ask = float(ticker["a"][0])
            bid = float(ticker["b"][0])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if not (math.isfinite(ask) and math.isfinite(bid) and ask > 0.0 and bid > 0.0 and ask >= bid):
            continue
        mid = (ask + bid) / 2.0
        vol_24h_usd: float | None = None
        v_raw = ticker.get("v")
        p_raw = ticker.get("p")
        if isinstance(v_raw, list) and len(v_raw) >= 2:
            try:
                vol_base = float(v_raw[1])
                vwap = mid
                if isinstance(p_raw, list) and len(p_raw) >= 2:
                    vwap_cand = float(p_raw[1])
                    if math.isfinite(vwap_cand) and vwap_cand > 0.0:
                        vwap = vwap_cand
                if math.isfinite(vol_base) and math.isfinite(vwap) and vol_base >= 0.0 and vwap > 0.0:
                    vol_24h_usd = vol_base * vwap
            except (TypeError, ValueError):
                vol_24h_usd = None
        quotes[symbol] = MarketQuote(
            symbol=symbol,
            mid=mid,
            bid=bid,
            ask=ask,
            timestamp=ts,
            volume_24h_usd=vol_24h_usd,
            source="kraken",
        )
    return quotes


def fetch_own_quote(cfg: BotConfig, symbol: str, now_ts: float | None = None) -> MarketQuote | None:
    ts = time.time() if now_ts is None else now_ts
    if cfg.price_feed_url:
        doc = fetch_json(cfg.price_feed_url.replace("{symbol}", quote(symbol, safe="")))
        if isinstance(doc, dict):
            raw_ts = doc.get("timestamp") if doc.get("timestamp") is not None else doc.get("ts")
            quote_ts = ts
            if raw_ts is not None:
                if isinstance(raw_ts, str):
                    quote_ts = parse_iso_ts(raw_ts)
                else:
                    quote_ts = float(raw_ts)
                    if quote_ts > 1e12:
                        quote_ts /= 1000.0
            vol_raw = doc.get("volume_24h_usd") if doc.get("volume_24h_usd") is not None else doc.get("quote_volume_24h")
            vol_usd = float(vol_raw) if vol_raw is not None else None
            bid_raw = doc.get("bid")
            ask_raw = doc.get("ask")
            mid_raw = doc.get(symbol)
            if mid_raw is None:
                for key in ("mid", "last", "price"):
                    if doc.get(key) is not None:
                        mid_raw = doc[key]
                        break
            if bid_raw is not None and ask_raw is not None:
                bid = float(bid_raw)
                ask = float(ask_raw)
                mid = float(mid_raw) if mid_raw is not None else (bid + ask) / 2.0
                return MarketQuote(symbol=symbol, mid=mid, bid=bid, ask=ask, timestamp=quote_ts, volume_24h_usd=vol_usd, source="price_feed_url")
            if mid_raw is not None:
                mid = float(mid_raw)
                return MarketQuote(symbol=symbol, mid=mid, bid=mid, ask=mid, timestamp=quote_ts, volume_24h_usd=vol_usd, source="price_feed_url")
    ref = cfg.reference_prices.get(symbol, cfg.reference_price)
    if ref is not None and math.isfinite(ref) and ref > 0.0:
        return MarketQuote(symbol=symbol, mid=ref, bid=ref, ask=ref, timestamp=ts, volume_24h_usd=None, source="reference")
    return None


def update_drawdown_state(persisted: PersistedState, equity: float, cfg: BotConfig, now_ts: float) -> dict[str, Any]:
    if equity > persisted.peak_equity:
        persisted.peak_equity = equity
        persisted.peak_equity_ts = now_ts
    peak = persisted.peak_equity if persisted.peak_equity > 0.0 else equity
    drawdown = max(0.0, (peak - equity) / peak) if peak > 0.0 else 0.0
    if drawdown >= cfg.max_drawdown_halt and not persisted.circuit_breaker_halted:
        persisted.circuit_breaker_halted = True
        persisted.circuit_breaker_reason = f"trailing_drawdown:{drawdown:.4f}>={cfg.max_drawdown_halt:.4f}"
    if persisted.circuit_breaker_halted:
        scale = 0.0
    elif drawdown >= cfg.drawdown_throttle_pct:
        scale = 0.5
    else:
        scale = 1.0
    return {
        "equity_usd": round(equity, 2),
        "peak_equity_usd": round(peak, 2),
        "drawdown_pct": round(drawdown, 6),
        "drawdown_throttle_pct": cfg.drawdown_throttle_pct,
        "max_drawdown_halt": cfg.max_drawdown_halt,
        "circuit_breaker_halted": persisted.circuit_breaker_halted,
        "circuit_breaker_reason": persisted.circuit_breaker_reason,
        "sizing_scale": scale,
    }


def extract_cash_available(account: Mapping[str, Any], equity: float) -> float:
    for key in ("buying_power", "cash", "available_cash"):
        val = account.get(key)
        if val is None or (isinstance(val, str) and not val.strip()):
            continue
        try:
            num = float(val)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(num):
            return 0.0
        return max(0.0, num)
    return max(0.0, equity) if math.isfinite(equity) else 0.0


def parse_positions(pos_payload: Mapping[str, Any], tracked_entries: Mapping[str, float]) -> dict[str, PositionInfo]:
    out: dict[str, PositionInfo] = {}
    items = pos_payload.get("items")
    if not isinstance(items, list):
        return out
    for item in items:
        if not isinstance(item, dict) or "symbol" not in item:
            continue
        sym = str(item["symbol"]).strip()
        if not sym:
            continue
        raw_qty = item.get("qty")
        qty_text = normalize_decimal_str(raw_qty)
        try:
            qty = float(qty_text)
        except ValueError:
            continue
        if not math.isfinite(qty) or qty < 0.0:
            continue
        if qty == 0.0:
            qty_text = "0"
        entry_price: float | None = None
        for key in ("avg_entry_price", "entry_price", "avg_price"):
            raw = item.get(key)
            if raw is not None:
                try:
                    num = float(raw)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(num) and num > 0.0:
                    entry_price = num
                    break
        if entry_price is None and sym in tracked_entries:
            tracked = tracked_entries[sym]
            if math.isfinite(tracked) and tracked > 0.0:
                entry_price = tracked
        out[sym] = PositionInfo(qty=qty, qty_text=qty_text, entry_price=entry_price)
    return out


def build_order_request(
    symbol: str,
    side: str,
    client_order_id: str,
    notional_usd: float | None = None,
    qty_text: str | None = None,
    allow_perps: bool = False,
) -> dict[str, Any]:
    req: dict[str, Any] = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "time_in_force": TIME_IN_FORCE,
    }
    if side == "buy":
        if notional_usd is None or not math.isfinite(notional_usd) or notional_usd <= 0.0:
            raise ValueError("Buy order requires positive notional_usd")
        floored = floor_usd(notional_usd)
        if floored <= 0.0:
            raise ValueError("Buy order notional rounds down to zero")
        notional_str = f"{floored:.2f}"
        if not DECIMAL_RE.fullmatch(notional_str):
            raise ValueError(f"Invalid decimal notional={notional_str!r}")
        req["notional"] = notional_str
    elif side == "sell":
        clean_qty = normalize_decimal_str(qty_text)
        if not DECIMAL_RE.fullmatch(clean_qty) or clean_qty == "0":
            raise ValueError(f"Sell order requires positive decimal qty_text (got {qty_text!r})")
        qty_val = float(clean_qty)
        if not math.isfinite(qty_val) or qty_val <= 0.0:
            raise ValueError(f"Sell order qty must be finite and positive (got {qty_text!r})")
        req["qty"] = clean_qty
    else:
        raise ValueError(f"Unsupported side={side!r}")
    assert_crypto_order(req, allow_perps=allow_perps)
    return req


def plan_cycle(
    runtime: BotRuntime,
    equity: float,
    cash_available: float,
    positions: Mapping[str, PositionInfo],
    quotes: Mapping[str, MarketQuote],
    now_ts: float,
    dry_run: bool = False,
) -> dict[str, Any]:
    if not math.isfinite(equity) or equity <= 0.0:
        raise ValueError("equity must be finite and positive")
    if not math.isfinite(cash_available) or cash_available < 0.0:
        cash_available = 0.0
    cfg = runtime.cfg
    persisted = runtime.persisted
    dd_state = update_drawdown_state(persisted, equity, cfg, now_ts)
    sizing_scale = float(dd_state["sizing_scale"])

    quote_checks: list[dict[str, Any]] = []
    valid_prices: dict[str, float] = {}
    signals: dict[str, SignalDecision] = {}
    raw_target_fracs: dict[str, float] = {}

    for symbol in cfg.symbols:
        q = quotes.get(symbol)
        if q is None:
            quote_checks.append({"symbol": symbol, "ok": False, "reason": "missing_quote"})
            continue
        buf = runtime.history.setdefault(symbol, deque(maxlen=128))
        last_ts = runtime.priced_at.get(symbol, 0.0)
        if last_ts > 0.0 and now_ts - last_ts > 4.0 * cfg.poll_sec:
            buf.clear()
        prev_price = buf[-1] if buf else None
        ok, why = validate_quote(q, now_ts, cfg, prev_price=prev_price)
        quote_checks.append(
            {
                "symbol": symbol,
                "ok": ok,
                "reason": why,
                "mid": round(q.mid, 6),
                "spread_bps": round(q.spread_bps, 2),
                "volume_24h_usd": round(q.volume_24h_usd, 2) if q.volume_24h_usd is not None else None,
                "source": q.source,
            }
        )
        if not ok:
            continue
        runtime.priced_at[symbol] = now_ts
        buf.append(q.mid)
        valid_prices[symbol] = q.mid

        pos = positions.get(symbol, PositionInfo())
        in_cooldown = now_ts < persisted.cooldowns.get(symbol, 0.0)
        decision = evaluate_signal(
            symbol=symbol,
            closes=list(buf),
            cfg=cfg,
            position=pos,
            in_cooldown=in_cooldown,
            circuit_breaker_halted=persisted.circuit_breaker_halted,
            drawdown_scale=sizing_scale,
        )
        signals[symbol] = decision
        if decision.target_frac >= 0.0:
            raw_target_fracs[symbol] = decision.target_frac
        elif pos.qty > 0.0:
            raw_target_fracs[symbol] = min(cfg.max_asset_frac, (pos.qty * q.mid * UNIT_MULTIPLIER) / equity)
        else:
            raw_target_fracs[symbol] = 0.0

    # Account for held positions lacking a valid quote this cycle so gross exposure never breaches the hard cap.
    unquoted_held_frac = 0.0
    for sym, pos in positions.items():
        if sym in valid_prices or not math.isfinite(pos.qty) or pos.qty <= 0.0:
            continue
        hist_buf = runtime.history.get(sym)
        mark = hist_buf[-1] if hist_buf else (pos.entry_price or 0.0)
        if math.isfinite(mark) and mark > 0.0:
            unquoted_held_frac += (pos.qty * mark * UNIT_MULTIPLIER) / equity
    remaining_gross_cap = max(0.0, cfg.max_gross_exposure - unquoted_held_frac)
    capped_fracs = cap_gross_exposure(raw_target_fracs, cfg.max_asset_frac, remaining_gross_cap)

    planned_orders: list[dict[str, Any]] = []
    remaining_cash = max(0.0, cash_available * 0.98)
    min_delta_usd = max(cfg.min_trade_usd, equity * cfg.rebalance_band_frac)
    max_order_usd = equity * min(EXCHANGE_MAX_ORDER_FRAC, cfg.max_asset_frac)

    # Emit exits / reductions first to free spot cash cleanly.
    ordered_symbols = sorted(
        valid_prices.keys(),
        key=lambda s: (0 if capped_fracs.get(s, 0.0) == 0.0 else 1, s),
    )
    for symbol in ordered_symbols:
        price = valid_prices[symbol]
        decision = signals[symbol]
        pos = positions.get(symbol, PositionInfo())
        unit_value = price * UNIT_MULTIPLIER
        current_value = pos.qty * unit_value
        if decision.action == "warmup" or decision.target_frac < 0.0:
            continue
        target_frac = capped_fracs.get(symbol, 0.0)
        target_value = equity * target_frac
        delta_usd = target_value - current_value
        if delta_usd < 0.0:
            if pos.qty <= 0.0:
                continue
            if target_frac > 0.0 and abs(delta_usd) < min_delta_usd:
                continue
            sell_qty = (
                normalize_decimal_str(pos.qty_text)
                if target_frac == 0.0
                else floor_qty(min(pos.qty, abs(delta_usd) / unit_value))
            )
            if sell_qty == "0" or float(sell_qty) <= 0.0:
                continue
            planned_orders.append(
                {
                    "symbol": symbol,
                    "side": "sell",
                    "qty_text": sell_qty,
                    "notional_usd": None,
                    "est_usd": round(float(sell_qty) * unit_value, 2),
                    "reason": decision.reason,
                    "is_full_exit": target_frac == 0.0,
                    "is_stop_loss": decision.reason.startswith("stop_loss:"),
                    "price": price,
                }
            )
            if target_frac == 0.0:
                remaining_cash += float(sell_qty) * unit_value * 0.98
        elif delta_usd > 0.0:
            if abs(delta_usd) < min_delta_usd:
                continue
            buy_usd = floor_usd(min(delta_usd, max_order_usd, remaining_cash))
            if buy_usd < min_delta_usd or buy_usd <= 0.0:
                continue
            if dry_run:
                cid_preview = f"mf1.{cfg.commit8}.{max(persisted.last_seq, int(now_ts)) + len(planned_orders) + 1}"
                order_req = build_order_request(
                    symbol=symbol,
                    side="buy",
                    client_order_id=cid_preview,
                    notional_usd=buy_usd,
                    allow_perps=cfg.allow_perps,
                )
            else:
                order_req = None
            planned_orders.append(
                {
                    "symbol": symbol,
                    "side": "buy",
                    "qty_text": None,
                    "notional_usd": round(buy_usd, 2),
                    "est_usd": round(buy_usd, 2),
                    "reason": decision.reason,
                    "is_full_exit": False,
                    "is_stop_loss": False,
                    "price": price,
                    **({"order_preview": order_req} if order_req is not None else {}),
                }
            )
            remaining_cash = max(0.0, remaining_cash - buy_usd)

    return {
        "drawdown_state": dd_state,
        "fill_pacing": evaluate_fill_pacing(persisted.window_fills_seen, now_ts),
        "quote_checks": quote_checks,
        "signals": [
            {
                "symbol": d.symbol,
                "action": d.action,
                "reason": d.reason,
                "target_frac": round(capped_fracs.get(d.symbol, 0.0), 6),
                "trend_z": round(d.trend_z, 4) if d.trend_z is not None else None,
                "ret_mid": round(d.ret_mid, 6) if d.ret_mid is not None else None,
                "ret_slow": round(d.ret_slow, 6) if d.ret_slow is not None else None,
                "sigma_daily": round(d.sigma_daily, 6) if d.sigma_daily is not None else None,
                "stretch_z": round(d.stretch_z, 4) if d.stretch_z is not None else None,
                "last_bar_z": round(d.last_bar_z, 4) if d.last_bar_z is not None else None,
                "pnl_pct": round(d.pnl_pct, 6) if d.pnl_pct is not None else None,
            }
            for d in signals.values()
        ],
        "gross_target_exposure": round(sum(abs(v) for v in capped_fracs.values()), 6),
        "planned_orders": planned_orders,
    }


def run_step(
    runtime: BotRuntime,
    now_ts: float | None = None,
    api_fn: Callable[[str, str, str, dict[str, Any] | None], dict[str, Any]] = api_json,
    public_quote_fn: Callable[[Sequence[str], float | None], dict[str, MarketQuote]] = fetch_kraken_quotes,
    own_quote_fn: Callable[[BotConfig, str, float | None], MarketQuote | None] = fetch_own_quote,
) -> dict[str, Any]:
    t = time.time() if now_ts is None else now_ts
    cfg = runtime.cfg
    persisted = runtime.persisted

    account = api_fn(cfg.base_url, runtime.api_key, "/v1/account", None)
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError("Account equity unavailable or non-positive")
    cash_available = extract_cash_available(account, equity)

    pos_list = api_fn(cfg.base_url, runtime.api_key, "/v1/positions", None)
    positions = parse_positions(pos_list, persisted.entry_prices)

    quotes: dict[str, MarketQuote] = {}
    if cfg.use_public_prices:
        try:
            quotes = public_quote_fn(cfg.symbols, t)
        except Exception as exc:
            print(f"[{utc_now_iso(t)}] price source failed, cycle skipped: {exc}", file=sys.stderr)
            return {"status": "price_feed_error", "error": str(exc), "executed": []}
    else:
        for sym in cfg.symbols:
            try:
                q = own_quote_fn(cfg, sym, t)
            except Exception as exc:
                print(f"[{utc_now_iso(t)}] {sym} quote failed: {exc}", file=sys.stderr)
                continue
            if q is not None:
                quotes[sym] = q

    plan = plan_cycle(runtime, equity, cash_available, positions, quotes, t, dry_run=False)
    pacing = plan["fill_pacing"]
    if pacing["status"] == "behind_pace":
        print(
            f"[{utc_now_iso(t)}] pacing warning: window_fills={pacing['window_fills']}/{pacing['min_fills']} "
            f"(expected {pacing['expected_fills_at_pace']}, remaining {pacing['remaining_hours']}h)",
            file=sys.stderr,
        )

    executed: list[dict[str, Any]] = []
    for item in plan["planned_orders"]:
        symbol = item["symbol"]
        side = item["side"]
        cid = persisted.next_client_order_id(now_ts=t, state_file=cfg.state_file)
        order_request = build_order_request(
            symbol=symbol,
            side=side,
            client_order_id=cid,
            notional_usd=item["notional_usd"],
            qty_text=item["qty_text"],
            allow_perps=cfg.allow_perps,
        )
        persisted.record_order_attempt(cid, state_file=cfg.state_file, now_ts=t)
        try:
            accepted = api_fn(cfg.base_url, runtime.api_key, "/v1/orders", order_request)
        except (RuntimeError, OSError) as exc:
            print(f"[{utc_now_iso(t)}] {symbol} order refused id={cid}: {exc}", file=sys.stderr)
            continue
        accepted_order = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        accepted_receipt = accepted.get("receipt") if isinstance(accepted.get("receipt"), dict) else {}
        order_status = str(accepted_order.get("status", "accepted"))
        order_id = str(accepted_receipt.get("order_id") or accepted_order.get("id") or "")
        try:
            filled_qty = float(accepted_order.get("filled_qty") or 0.0)
        except (TypeError, ValueError):
            filled_qty = 0.0
        if (math.isfinite(filled_qty) and filled_qty > 0.0) or order_status == "filled":
            persisted.window_fills_seen += 1
        if side == "buy":
            prev_pos = positions.get(symbol, PositionInfo())
            fill_price = float(item["price"])
            buy_qty = float(item["notional_usd"] or 0.0) / fill_price if fill_price > 0.0 else 0.0
            if prev_pos.qty > 0.0 and prev_pos.entry_price is not None and buy_qty > 0.0:
                persisted.entry_prices[symbol] = (
                    prev_pos.qty * prev_pos.entry_price + buy_qty * fill_price
                ) / (prev_pos.qty + buy_qty)
            else:
                persisted.entry_prices[symbol] = fill_price
        elif item["is_full_exit"]:
            persisted.entry_prices.pop(symbol, None)
            cd = cfg.stop_loss_cooldown_sec if item["is_stop_loss"] else cfg.cooldown_sec
            persisted.cooldowns[symbol] = t + cd
        persisted.save(cfg.state_file, now_ts=t)
        size_desc = f"${order_request['notional']}" if "notional" in order_request else str(order_request["qty"])
        print(
            f"[{utc_now_iso(t)}] {side} {size_desc} {symbol} id={cid} order={order_id} "
            f"status={order_status} reason={item['reason']}"
        )
        executed.append({"symbol": symbol, "side": side, "client_order_id": cid, "order_id": order_id, "status": order_status})

    persisted.save(cfg.state_file, now_ts=t)
    return {"status": "ok", "plan": plan, "executed": executed}


def build_synthetic_dry_run_series(symbol: str, bars: int = 28) -> list[float]:
    """Deterministic offline price bars for verifying --dry-run without network access."""
    base_prices = {
        "BTC-USD": 95000.0,
        "ETH-USD": 3400.0,
        "SOL-USD": 190.0,
        "LINK-USD": 22.0,
    }
    base = base_prices.get(symbol, 100.0)
    if symbol == "BTC-USD":
        # Steady upward drift with mild realistic oscillation -> triggers long entry cleanly.
        return [round(base * math.exp(0.00055 * i + 0.0004 * math.sin(i * 0.7)), 4) for i in range(bars)]
    if symbol == "ETH-USD":
        # Gentle drift with slightly higher variance -> tests fractional MPPM sizing.
        return [round(base * math.exp(0.00035 * i + 0.0007 * math.cos(i * 0.9)), 4) for i in range(bars)]
    if symbol == "SOL-USD":
        # Sharp vertical spike on final bar -> tests overextension filter.
        pts = [base * math.exp(0.0003 * i + 0.0003 * math.sin(i)) for i in range(bars - 1)]
        pts.append(pts[-1] * 1.022)
        return [round(p, 4) for p in pts]
    # Flat/mildly negative drift -> stays in cash.
    return [round(base * math.exp(-0.0002 * i + 0.0004 * math.sin(i * 0.8)), 4) for i in range(bars)]


def run_dry_run(
    cfg: BotConfig,
    rejected_symbols: list[str],
    equity: float = 10_000.0,
    window_fills: int = 0,
    live_quotes: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    t = time.time() if now_ts is None else now_ts
    persisted = PersistedState(commit8=cfg.commit8, last_seq=int(t), peak_equity=equity, peak_equity_ts=t, window_fills_seen=window_fills)
    runtime = BotRuntime(cfg=cfg, api_key="", persisted=persisted)

    quotes: dict[str, MarketQuote] = {}
    if live_quotes:
        quotes = fetch_kraken_quotes(cfg.symbols, now_ts=t)
        for sym, q in quotes.items():
            # Seed only 1 live quote (warmup) when running single-shot read-only live quote check.
            runtime.history.setdefault(sym, deque(maxlen=128))
            runtime.priced_at[sym] = 0.0
    else:
        for sym in cfg.symbols:
            series = build_synthetic_dry_run_series(sym, bars=cfg.slow_window + 4)
            runtime.history[sym] = deque(series[:-1], maxlen=128)
            runtime.priced_at[sym] = t - cfg.poll_sec
            last_p = series[-1]
            half_spread = last_p * 0.0003  # 6 bps total spread
            quotes[sym] = MarketQuote(
                symbol=sym,
                mid=last_p,
                bid=last_p - half_spread,
                ask=last_p + half_spread,
                timestamp=t,
                volume_24h_usd=150_000_000.0,
                source="synthetic_offline",
            )

    plan = plan_cycle(runtime, equity=equity, cash_available=equity, positions={}, quotes=quotes, now_ts=t, dry_run=True)

    # Preview-only deterministic tags for every planned order.
    previews: list[dict[str, Any]] = []
    tagged_ok = 0
    for idx, item in enumerate(plan["planned_orders"], start=1):
        cid = f"mf1.{cfg.commit8}.{int(t) + idx}"
        order_req = build_order_request(
            symbol=item["symbol"],
            side=item["side"],
            client_order_id=cid,
            notional_usd=item["notional_usd"],
            qty_text=item["qty_text"],
            allow_perps=cfg.allow_perps,
        )
        if is_valid_order_tag(cid):
            tagged_ok += 1
        previews.append(
            {
                "reason": item["reason"],
                "est_usd": item["est_usd"],
                "order": order_req,
            }
        )

    sample_daily = [0.0020, 0.0015, -0.0010, 0.0025, 0.0010, 0.0008, 0.0012, 0.0005]
    sample_eq = [equity]
    for r in sample_daily:
        sample_eq.append(sample_eq[-1] * (1.0 + r))
    tagged_share = (tagged_ok / len(previews)) if previews else 1.0

    return {
        "mode": "dry_run",
        "quote_mode": "live_readonly_kraken" if live_quotes else "synthetic_offline",
        "competition": COMPETITION_SLUG,
        "asset_class": ASSET_CLASS,
        "commit8": cfg.commit8,
        "equity_usd": equity,
        "gamma": cfg.gamma,
        "max_asset_frac": cfg.max_asset_frac,
        "max_gross_exposure": cfg.max_gross_exposure,
        "allow_perps": cfg.allow_perps,
        "symbols_configured": list(cfg.symbols),
        "symbols_rejected": rejected_symbols,
        "drawdown_state": plan["drawdown_state"],
        "fill_pacing": plan["fill_pacing"],
        "sample_mppm": {
            "gamma10": round(compute_mppm(sample_daily, gamma=MPPM_GAMMA_PRIMARY), 4),
            "gamma3": round(compute_mppm(sample_daily, gamma=MPPM_GAMMA_SECONDARY), 4),
            "max_drawdown": round(compute_max_drawdown(sample_eq), 6),
        },
        "quote_checks": plan["quote_checks"],
        "signals": plan["signals"],
        "gross_target_exposure": plan["gross_target_exposure"],
        "planned_orders": previews,
        "tagging": {
            "valid_format_all": tagged_ok == len(previews),
            "tagged_share": tagged_share,
            "required_min": MIN_TAGGED_SHARE,
        },
        "network_mutations": 0,
    }


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live crypto trading bot for predicted-crypto-week-02 (stdlib only)")
    parser.add_argument("--dry-run", action="store_true", help="Print structured JSON plan without placing orders or needing CT_API_KEY")
    parser.add_argument("--live-quotes", action="store_true", help="With --dry-run, perform read-only Kraken Ticker fetch")
    parser.add_argument("--once", action="store_true", help="Run a single live strategy cycle and exit")
    parser.add_argument("--symbols", type=str, default="", help="Comma-separated crypto symbols override")
    parser.add_argument("--equity", type=float, default=10_000.0, help="Equity USD assumption for --dry-run")
    parser.add_argument("--window-fills", type=int, default=0, help="Known window_fills count for --dry-run pacing check")
    parser.add_argument("--state-file", type=str, default="", help="Path for persisted monotonic order counter & risk state")
    parser.add_argument("--reset-circuit-breaker", action="store_true", help="Explicitly clear a persisted circuit breaker halt")
    return parser.parse_args(argv)


def load_config(args: argparse.Namespace) -> tuple[BotConfig, list[str]]:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or DEFAULT_BASE_URL
    allow_perps = os.environ.get("ALLOW_PERPS", "0").strip() == "1"
    raw_symbols = args.symbols.strip() or os.environ.get("TRADE_SYMBOLS", ",".join(DEFAULT_SYMBOLS))
    requested = [s.strip() for s in raw_symbols.split(",") if s.strip()]
    accepted, rejected = filter_crypto_universe(requested, allow_perps=allow_perps)
    if not accepted:
        raise CryptoGuardError(f"No allowed crypto symbols remain after allowlist filtering (rejected={rejected})")

    if args.dry_run:
        commit8_raw = os.environ.get("RACE_COMMIT8", "").strip() or "00000000"
    else:
        commit8_raw = required_env("RACE_COMMIT8")

    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "60")))
    max_asset_frac = float(os.environ.get("MAX_POSITION_FRAC", "0.08"))
    max_gross_exposure = float(os.environ.get("MAX_GROSS_EXPOSURE", "0.32"))
    price_feed_url = os.environ.get("PRICE_FEED_URL", "").strip()
    reference_prices = parse_reference_prices()
    ref_single_raw = os.environ.get("REFERENCE_PRICE", "").strip()
    reference_price = float(ref_single_raw) if ref_single_raw else None
    if reference_price is not None and (not math.isfinite(reference_price) or reference_price <= 0.0):
        raise ValueError("REFERENCE_PRICE must be a positive finite number")
    use_public_prices = not (price_feed_url or os.environ.get("REFERENCE_PRICES", "").strip() or ref_single_raw)

    state_file_raw = args.state_file.strip() or os.environ.get("STATE_FILE", "").strip()
    if args.dry_run:
        state_file: Path | None = None
    elif state_file_raw:
        state_file = Path(state_file_raw)
    else:
        state_file = Path(__file__).resolve().parent / ".bot_state.json"

    cfg = BotConfig(
        base_url=base_url,
        commit8=commit8_raw,
        symbols=accepted,
        poll_sec=poll_sec,
        max_asset_frac=max_asset_frac,
        max_gross_exposure=max_gross_exposure,
        allow_perps=allow_perps,
        price_feed_url=price_feed_url,
        reference_prices=reference_prices,
        reference_price=reference_price,
        use_public_prices=use_public_prices,
        state_file=state_file,
    )
    return cfg, rejected


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    cfg, rejected = load_config(args)
    if args.dry_run:
        if not math.isfinite(args.equity) or args.equity <= 0.0:
            raise ValueError("--equity must be a positive finite number")
        report = run_dry_run(
            cfg=cfg,
            rejected_symbols=rejected,
            equity=args.equity,
            window_fills=args.window_fills,
            live_quotes=args.live_quotes,
        )
        print(json.dumps(report, indent=2))
        return 0

    if rejected:
        print(f"Skipping non-crypto/disallowed symbols: {', '.join(rejected)}", file=sys.stderr)

    api_key = required_env("CT_API_KEY")
    run_once = args.once or os.environ.get("ONCE", "") == "1"
    persisted = PersistedState.load(cfg.state_file, cfg.commit8)
    if args.reset_circuit_breaker or os.environ.get("RESET_CIRCUIT_BREAKER", "") == "1":
        persisted.circuit_breaker_halted = False
        persisted.circuit_breaker_reason = ""
        persisted.peak_equity = 0.0
        persisted.save(cfg.state_file)
    runtime = BotRuntime(cfg=cfg, api_key=api_key, persisted=persisted)

    print(
        f"Starting {COMPETITION_SLUG} bot (asset_class={ASSET_CLASS}, tif={TIME_IN_FORCE}, "
        f"symbols={','.join(cfg.symbols)}, commit8={cfg.commit8}, max_asset_frac={cfg.max_asset_frac}, "
        f"max_gross_exposure={cfg.max_gross_exposure}, allow_perps={cfg.allow_perps})"
    )

    while True:
        try:
            run_step(runtime)
        except Exception as exc:
            print(f"[{utc_now_iso()}] cycle error: {exc}", file=sys.stderr)
        if run_once:
            break
        time.sleep(cfg.poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
