"""Live crypto trading bot for predicted-crypto-week-02 (Python 3.13, stdlib only).

Helios Crypto v4 (`C10_mr4h_0.36x_tr20`): closed-1h 4h-Exhaustion-Turn Mean-Reversion targeting
annualized MPPM(gamma=10) over 8 UTC calendar-day splits:
- 10 highest-volume Hyperliquid perpetuals on predicted.gg (BTC, ETH, HYPE, ZEC, SOL, NEAR, XRP,
  DOGE, ADA, UNI; ALLOW_PERPS=0/false/no falls back to spot-only BTC-USD style allowlist).
- Fetches 32h of Hyperliquid 1h candleSnapshot bars and strictly drops any open trailing candle so
  signals run ONLY on closed 1h bars (>= 25 closes), paired with live l2Book mid turn_intact guard
  and metaAndAssetCtxs hourly funding/volume metadata.
- Sizing: MAX_POSITIONS=3 ranked by abs(mr_score), TARGET_ASSET_FRAC=0.36 (0.40 hard cap),
  MAX_SINGLE_ORDER_FRAC=0.24 (2-leg staged entry/exit via cap_qty_to_order_usd + min_qty dust
  guard), MAX_GROSS_FRAC=1.08 (1.12 hard cap), and persistent 2-leg close latch (pending_exits).
- Risk guards: live 30s stop-loss (-2.2%, 1h cd), trailing profit lock (+2.0% arm, 0.70% giveback,
  +0.40% floor, 4h cd), 2h min hold before signal exit, 18h max hold (4h cd), legacy v3 cleanup,
  UTC-day profit banking (+3.8% anytime, +1.7% at utc_hour >= 20), one-shot 4h loss cooldown
  (-1.0%), full-day loss lock (-1.5%), account DD throttle (1.8%) / halt (3.5%), SIGHUP ignored.
- Order discipline: mf1.<commit8>.<n> wall-clock-floored monotonic tagging saved BEFORE POST
  /v1/orders, mf1: bind order cancellation protection, exact Decimal ROUND_FLOOR qty +
  position_effect ("open"/"close") on perps (never notional, no direct flips).

Uses real predicted.gg OpenAPI endpoints only: GET /v1/account, GET /v1/positions,
GET /v1/instruments, GET /v1/agents/<handle>/window, POST /v1/orders.
"""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import json
import math
import os
from pathlib import Path
import re
import signal
import sys
import time
from typing import Any, Callable, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

COMPETITION_SLUG = "predicted-crypto-week-02"
STRATEGY_VERSION = "v4"
STRATEGY_NAME = "C10_mr4h_0.36x_tr20"
RACE_START_ISO = "2026-12-28T21:54:00Z"
RACE_END_ISO = "2027-01-04T21:54:00Z"
GENESIS_AFTER_ISO = "2026-12-26T18:30:00Z"
DEFAULT_BASE_URL = "https://api.predicted.gg"
HYPERLIQUID_INFO_URL = "https://api.hyperliquid.xyz/info"
KRAKEN_TICKER_URL = "https://api.kraken.com/0/public/Ticker"
KRAKEN_OHLC_URL = "https://api.kraken.com/0/public/OHLC"
USER_AGENT = "predicted-crypto-week-02-mppm-bot/4.0"

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
QTY_DECIMALS = 6
UNIT_MULTIPLIER = 1.0

# Closed-1h candle & mean-reversion signal parameters
BAR_SEC = 3600
CANDLE_INTERVAL = "1h"
CANDLE_LOOKBACK_HOURS = 32
MIN_CLOSED_BARS = 25
HISTORY_SEED_BARS = 60
HISTORY_MAXLEN = 128
MR_VOL_FLOOR = 0.0015
MR_ENTRY_Z = 1.60
MR_DECAY_EXIT_SCORE = -0.20
MR_REVERSION_EXIT_SCORE = -0.50
MAX_FUNDING_HOURLY = 0.0003

MPPM_GAMMA_PRIMARY = 10.0
MPPM_GAMMA_SECONDARY = 3.0
PERIODS_PER_YEAR = 365.0
RUIN_FLOOR_MPPM = -100.0

TARGET_ASSET_FRAC = 0.36
HARD_MAX_ASSET_FRAC = 0.40
MAX_SINGLE_ORDER_FRAC = 0.24
EXCHANGE_MAX_ORDER_FRAC = MAX_SINGLE_ORDER_FRAC
MAX_GROSS_FRAC = 1.08
HARD_MAX_GROSS_EXPOSURE = 1.12
MAX_POSITIONS = 3
MAX_CONCURRENT_POSITIONS = MAX_POSITIONS
MIN_HOLD_SEC = 7200.0
MAX_HOLD_SEC = 64800.0
MIN_WINDOW_FILLS = 10
MIN_TAGGED_SHARE = 0.80

COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")
CLIENT_ORDER_ID_RE = re.compile(r"^mf1\.[0-9a-f]{8}\.[1-9][0-9]*$")
DECIMAL_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
SIGNED_DECIMAL_RE = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")
SPOT_SYMBOL_RE = re.compile(r"^([A-Z0-9]{2,12})-USD$")
PERP_SYMBOL_RE = re.compile(r"^([A-Z0-9]{2,12})-PERP\.HYPERLIQUID$")
RETRYABLE_HTTP_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
HTTP_MAX_RETRIES = 3
HTTP_MAX_RETRY_DELAY_SEC = 10.0

DEFAULT_SYMBOLS: tuple[str, ...] = (
    "BTC-PERP.HYPERLIQUID",
    "ETH-PERP.HYPERLIQUID",
    "HYPE-PERP.HYPERLIQUID",
    "ZEC-PERP.HYPERLIQUID",
    "SOL-PERP.HYPERLIQUID",
    "NEAR-PERP.HYPERLIQUID",
    "XRP-PERP.HYPERLIQUID",
    "DOGE-PERP.HYPERLIQUID",
    "ADA-PERP.HYPERLIQUID",
    "UNI-PERP.HYPERLIQUID",
)
UNIVERSE: tuple[str, ...] = DEFAULT_SYMBOLS

PERP_SPEC_DEFAULTS: dict[str, tuple[str, str]] = {
    "BTC": ("0.00001", "0.00001"),
    "ETH": ("0.0001", "0.0001"),
    "SOL": ("0.01", "0.01"),
    "HYPE": ("0.01", "0.01"),
    "ZEC": ("0.01", "0.01"),
    "NEAR": ("0.1", "0.1"),
    "UNI": ("0.1", "0.1"),
    "ADA": ("1", "1"),
    "DOGE": ("1", "1"),
    "XRP": ("1", "1"),
}

ALLOWED_CRYPTO_BASES: frozenset[str] = frozenset(
    {
        "BTC",
        "ETH",
        "SOL",
        "HYPE",
        "ZEC",
        "DOGE",
        "ALGO",
        "ENA",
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
    """Raised when commit8, client_order_id, or bind-order protection rules are violated."""


def install_signal_handlers() -> None:
    """Ignore SIGHUP so detached daemon sessions survive SSH/terminal hangup."""
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_IGN)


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


def utc_date_str(ts: float | None = None) -> str:
    t = time.time() if ts is None else ts
    return datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%d")


def utc_hour_of_day(ts: float | None = None) -> int:
    t = time.time() if ts is None else ts
    return datetime.fromtimestamp(t, tz=timezone.utc).hour


def parse_bool_env(name: str, default: bool = True, raw: str | None = None) -> bool:
    """Parse boolean env var: unset/empty -> default; 1/true/yes -> True; 0/false/no -> False."""
    text = (os.environ.get(name, "") if raw is None else raw).strip().lower()
    if not text:
        return default
    if text in ("1", "true", "yes"):
        return True
    if text in ("0", "false", "no"):
        return False
    raise ValueError(f"Invalid boolean value for {name}={text!r}; expected 1/true/yes or 0/false/no")


def is_perp_symbol(symbol: str) -> bool:
    return bool(PERP_SYMBOL_RE.fullmatch(symbol.strip()))


def is_spot_symbol(symbol: str) -> bool:
    return bool(SPOT_SYMBOL_RE.fullmatch(symbol.strip()))


def symbol_base(symbol: str) -> str:
    """Extract canonical base ticker from BTC-PERP.HYPERLIQUID or BTC-USD."""
    sym = symbol.strip()
    perp_match = PERP_SYMBOL_RE.fullmatch(sym)
    if perp_match:
        return perp_match.group(1)
    spot_match = SPOT_SYMBOL_RE.fullmatch(sym)
    if spot_match:
        return spot_match.group(1)
    return ""


def is_allowed_crypto_symbol(symbol: str, allow_perps: bool = True) -> bool:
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


def is_protected_bind_order(client_order_id: str) -> bool:
    """Bind orders (client_order_id starting with 'mf1:') must NEVER be cancelled."""
    return str(client_order_id).strip().startswith("mf1:")


def assert_not_bind_order(client_order_id: str) -> None:
    if is_protected_bind_order(client_order_id):
        raise TaggingError(f"Refusing to cancel protected bind order client_order_id={client_order_id!r}")


def assert_crypto_order(order_request: Mapping[str, Any], allow_perps: bool = True) -> None:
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


def _decimal_to_plain(d: Decimal) -> str:
    if not d.is_finite() or d == 0:
        return "0"
    plain = format(d, "f")
    if "." in plain:
        plain = plain.rstrip("0").rstrip(".")
    return "0" if plain in ("", "-0") else plain


def normalize_decimal_str(raw: Any) -> str:
    """Convert a numeric or string quantity to a plain positive non-scientific decimal string, or '0'."""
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
    plain = _decimal_to_plain(d)
    return plain if DECIMAL_RE.fullmatch(plain) and Decimal(plain) > 0 else "0"


def normalize_signed_decimal_str(raw: Any) -> str:
    """Convert a signed numeric or string quantity to a plain non-scientific decimal string, or '0'."""
    if raw is None or isinstance(raw, bool):
        return "0"
    text = str(raw).strip()
    if not text:
        return "0"
    try:
        d = Decimal(text)
    except InvalidOperation:
        return "0"
    if not d.is_finite() or d == 0:
        return "0"
    if SIGNED_DECIMAL_RE.fullmatch(text):
        return text if text != "-0" else "0"
    plain = _decimal_to_plain(d)
    return plain if SIGNED_DECIMAL_RE.fullmatch(plain) and Decimal(plain) != 0 else "0"


@dataclass(frozen=True)
class InstrumentSpec:
    qty_increment: str
    min_qty: str


def get_instrument_spec(symbol: str, specs: Mapping[str, InstrumentSpec] | None = None) -> InstrumentSpec | None:
    if specs and symbol in specs:
        return specs[symbol]
    if is_perp_symbol(symbol):
        base = symbol_base(symbol)
        if base in PERP_SPEC_DEFAULTS:
            inc, min_q = PERP_SPEC_DEFAULTS[base]
            return InstrumentSpec(qty_increment=inc, min_qty=min_q)
    return None


def format_qty_for_instrument(
    qty: float | str | Decimal,
    qty_increment: str | None,
    min_qty: str | None,
) -> str:
    """Floor qty to an exact plain decimal multiple of qty_increment; return '0' if < min_qty."""
    if isinstance(qty, bool):
        return "0"
    try:
        d_qty = qty if isinstance(qty, Decimal) else Decimal(str(qty).strip())
    except InvalidOperation:
        return "0"
    if not d_qty.is_finite() or d_qty <= 0:
        return "0"

    inc_text = normalize_decimal_str(qty_increment) if qty_increment is not None else "0"
    if inc_text != "0":
        d_inc = Decimal(inc_text)
        steps = (d_qty / d_inc).to_integral_value(rounding=ROUND_FLOOR)
        floored = steps * d_inc
    else:
        scale = Decimal(10) ** QTY_DECIMALS
        floored = (d_qty * scale).to_integral_value(rounding=ROUND_FLOOR) / scale

    if floored <= 0:
        return "0"
    min_text = normalize_decimal_str(min_qty) if min_qty is not None else "0"
    if min_text != "0" and floored < Decimal(min_text):
        return "0"
    plain = _decimal_to_plain(floored)
    return plain if DECIMAL_RE.fullmatch(plain) and Decimal(plain) > 0 else "0"


def cap_qty_to_order_usd(
    qty: float | str | Decimal,
    price: float,
    max_order_usd: float,
    qty_increment: str | None,
    min_qty: str | None,
) -> str:
    """Cap qty to max_order_usd / price via exact Decimal division, floored to qty_increment."""
    if isinstance(qty, bool) or not (math.isfinite(price) and price > 0.0 and math.isfinite(max_order_usd) and max_order_usd > 0.0):
        return "0"
    try:
        d_qty = qty if isinstance(qty, Decimal) else Decimal(str(qty).strip())
    except InvalidOperation:
        return "0"
    if not d_qty.is_finite() or d_qty <= 0:
        return "0"
    d_cap = Decimal(str(max_order_usd)) / Decimal(str(price))
    return format_qty_for_instrument(min(d_qty, d_cap), qty_increment, min_qty)


def _step_down_for_tradeable_remainder(
    pos_abs_qty_text: str,
    close_qty_text: str,
    qty_increment: str | None,
    min_qty: str | None,
) -> str:
    """If a clipped exit leaves 0 < remainder < min_qty, step close_qty down so Leg 2 stays tradeable."""
    min_text = normalize_decimal_str(min_qty) if min_qty is not None else "0"
    inc_text = normalize_decimal_str(qty_increment) if qty_increment is not None else "0"
    if min_text == "0":
        return close_qty_text
    try:
        d_pos = Decimal(pos_abs_qty_text)
        d_close = Decimal(close_qty_text)
        d_min = Decimal(min_text)
        d_inc = Decimal(inc_text) if inc_text != "0" else d_min
    except InvalidOperation:
        return close_qty_text
    rem = d_pos - d_close
    if rem <= 0 or rem >= d_min or d_pos < (d_min * 2):
        return close_qty_text
    # Target close <= d_pos - d_min, aligned to d_inc.
    adjusted = format_qty_for_instrument(d_pos - d_min, inc_text if inc_text != "0" else None, min_text)
    if adjusted != "0" and Decimal(adjusted) >= d_min:
        return adjusted
    return close_qty_text


def compute_mppm(
    daily_returns: Sequence[float],
    rf_returns: Sequence[float] | None = None,
    gamma: float = MPPM_GAMMA_PRIMARY,
    periods_per_year: float = PERIODS_PER_YEAR,
    liquidations: int = 0,
    close_equities: Sequence[float] | None = None,
) -> float:
    """Compute annualized Manipulation-Proof Performance Measure (Goetzmann et al. 2007)."""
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
    poll_sec: int = 30
    bar_sec: int = BAR_SEC
    gamma: float = MPPM_GAMMA_PRIMARY
    max_asset_frac: float = TARGET_ASSET_FRAC
    max_gross_exposure: float = MAX_GROSS_FRAC
    max_single_order_frac: float = MAX_SINGLE_ORDER_FRAC
    max_concurrent_positions: int = MAX_POSITIONS
    allow_perps: bool = True
    min_trade_usd: float = 10.0
    rebalance_band_frac: float = 0.01
    add_spacing_sec: float = 25.0
    min_hold_sec: float = MIN_HOLD_SEC
    max_hold_sec: float = MAX_HOLD_SEC
    # Closed-1h mr4h_turn signal parameters
    mr_entry_z: float = MR_ENTRY_Z
    mr_vol_floor: float = MR_VOL_FLOOR
    mr_decay_exit_score: float = MR_DECAY_EXIT_SCORE
    mr_reversion_exit_score: float = MR_REVERSION_EXIT_SCORE
    max_funding_hourly: float = MAX_FUNDING_HOURLY
    # Quote quality guards
    max_spread_bps: float = 15.0
    max_quote_age_sec: float = 120.0
    min_volume_24h_usd: float = 3_000_000.0
    max_tick_jump: float = 0.25
    # Per-position exits & cooldowns
    stop_loss_pct: float = 0.022
    stop_loss_cooldown_sec: float = 3600.0
    trailing_activate_pct: float = 0.020
    trailing_giveback_pct: float = 0.0070
    trailing_floor_pct: float = 0.0040
    trailing_cooldown_sec: float = 14_400.0
    max_hold_cooldown_sec: float = 14_400.0
    cooldown_sec: float = 1800.0
    # Account-level drawdown controls
    drawdown_throttle_pct: float = 0.018
    max_drawdown_halt: float = 0.035
    # UTC-day profit banking & loss cooldown (aligned to 00:00:00 UTC splits)
    utc_day_profit_bank_pct: float = 0.038
    utc_day_late_hour: int = 20
    utc_day_late_profit_bank_pct: float = 0.017
    utc_day_loss_cooldown_pct: float = 0.010
    utc_day_loss_cooldown_sec: float = 14_400.0
    utc_day_loss_lock_pct: float = 0.015
    window_cache_ttl_sec: float = 300.0
    agent_handle: str = ""
    # Feed & persistence
    price_feed_url: str = ""
    reference_prices: dict[str, float] = field(default_factory=dict)
    reference_price: float | None = None
    use_public_prices: bool = True
    state_file: Path | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "commit8", validate_commit8(self.commit8))
        object.__setattr__(self, "poll_sec", max(10, int(self.poll_sec)))
        object.__setattr__(self, "bar_sec", max(60, int(self.bar_sec)))
        object.__setattr__(self, "max_concurrent_positions", max(1, int(self.max_concurrent_positions)))
        object.__setattr__(self, "min_hold_sec", max(0.0, float(self.min_hold_sec)))
        object.__setattr__(self, "max_hold_sec", max(self.min_hold_sec, float(self.max_hold_sec)))
        if not math.isfinite(self.gamma) or self.gamma <= 0.0:
            raise ValueError("gamma must be a positive finite number")
        if not all(
            math.isfinite(x) for x in (self.max_asset_frac, self.max_gross_exposure, self.max_single_order_frac)
        ):
            raise ValueError("exposure caps must be finite numbers")
        object.__setattr__(self, "max_asset_frac", min(HARD_MAX_ASSET_FRAC, max(0.01, float(self.max_asset_frac))))
        object.__setattr__(
            self,
            "max_gross_exposure",
            min(HARD_MAX_GROSS_EXPOSURE, max(0.01, float(self.max_gross_exposure))),
        )
        object.__setattr__(
            self,
            "max_single_order_frac",
            min(MAX_SINGLE_ORDER_FRAC, max(0.01, float(self.max_single_order_frac))),
        )


@dataclass(frozen=True)
class MarketQuote:
    symbol: str
    mid: float
    bid: float
    ask: float
    timestamp: float
    volume_24h_usd: float | None = None
    source: str = "unknown"
    funding_hourly: float | None = None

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

    @property
    def abs_qty_text(self) -> str:
        return normalize_decimal_str(self.qty_text.lstrip("+-"))


@dataclass(frozen=True)
class SignalDecision:
    symbol: str
    action: str
    reason: str
    target_frac: float
    mr_score: float = 0.0
    zf: float | None = None
    r1: float | None = None
    rf: float | None = None
    sh: float | None = None
    turn_intact: bool | None = None
    pnl_pct: float | None = None
    peak_ret: float | None = None
    funding_hourly: float | None = None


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


def compute_position_pnl_pct(position: PositionInfo, current_price: float) -> float | None:
    if (
        position.qty == 0.0
        or position.entry_price is None
        or not math.isfinite(position.entry_price)
        or position.entry_price <= 0.0
        or not math.isfinite(current_price)
        or current_price <= 0.0
    ):
        return None
    if position.qty > 0.0:
        return (current_price - position.entry_price) / position.entry_price
    return (position.entry_price - current_price) / position.entry_price


def compute_mr4h_signal(
    closes: Sequence[float],
    live_mid: float | None = None,
    *,
    entry_z: float = MR_ENTRY_Z,
    vol_floor: float = MR_VOL_FLOOR,
) -> dict[str, Any]:
    """Compute closed-1h 4h-Exhaustion-Turn Mean-Reversion (mr4h_turn) features and score."""
    if len(closes) < MIN_CLOSED_BARS:
        return {"ready": False, "reason": f"insufficient_bars:{len(closes)}/{MIN_CLOSED_BARS}"}
    c = [float(p) for p in closes[-MIN_CLOSED_BARS:]]
    if any((not math.isfinite(p) or p <= 0.0) for p in c):
        return {"ready": False, "reason": "invalid_history"}

    rets = [math.log(c[i] / c[i - 1]) for i in range(len(c) - 24, len(c))]
    mean_r = sum(rets) / len(rets)
    sh = max(vol_floor, math.sqrt(sum((x - mean_r) ** 2 for x in rets) / len(rets)))
    rf = c[-1] / c[-5] - 1.0
    zf = rf / (sh * 2.0)
    r1 = c[-1] / c[-2] - 1.0
    if live_mid is None:
        eff_mid = c[-1]
        turn_intact = ((eff_mid / c[-2] - 1.0) * zf) < 0.0
    elif math.isfinite(live_mid) and live_mid > 0.0:
        turn_intact = ((live_mid / c[-2] - 1.0) * zf) < 0.0
    else:
        turn_intact = False

    if abs(zf) >= entry_z and (zf * r1) < 0.0 and turn_intact:
        mr_score = -zf
    else:
        mr_score = 0.0
    return {
        "ready": True,
        "reason": "ok",
        "mr_score": mr_score,
        "zf": zf,
        "rf": rf,
        "r1": r1,
        "sh": sh,
        "turn_intact": turn_intact,
    }


def cooldown_for_exit_reason(reason: str, cfg: BotConfig) -> float:
    if reason.startswith("stop_loss:"):
        return cfg.stop_loss_cooldown_sec
    if reason.startswith("trailing_profit_lock:"):
        return cfg.trailing_cooldown_sec
    if reason.startswith("max_hold:"):
        return cfg.max_hold_cooldown_sec
    if reason.startswith("utc_day_") or reason == "circuit_breaker_halt" or reason == "legacy_v3_cleanup":
        return 0.0
    return cfg.cooldown_sec


def evaluate_signal(
    symbol: str,
    closes: Sequence[float],
    cfg: BotConfig,
    position: PositionInfo | None = None,
    in_cooldown: bool = False,
    circuit_breaker_halted: bool = False,
    drawdown_scale: float = 1.0,
    funding_hourly: float | None = None,
    peak_ret: float | None = None,
    hold_sec: float | None = None,
    force_flatten_reason: str = "",
    live_mid: float | None = None,
    pending_exit_reason: str = "",
    is_legacy_position: bool = False,
) -> SignalDecision:
    pos = position if position is not None else PositionInfo()
    has_long = pos.qty > 0.0
    has_short = pos.qty < 0.0
    is_holding = has_long or has_short
    pos_sign = 1.0 if has_long else (-1.0 if has_short else 0.0)
    exit_action = "exit_long" if has_long else "exit_short"
    hold_action = "hold_long" if has_long else "hold_short"
    eff_price = live_mid if (live_mid is not None and math.isfinite(live_mid) and live_mid > 0.0) else (closes[-1] if closes else 0.0)
    clean_funding = funding_hourly if (funding_hourly is not None and math.isfinite(funding_hourly)) else None
    dd_scale = max(0.0, min(1.0, drawdown_scale))

    pnl_pct = compute_position_pnl_pct(pos, eff_price)
    eff_peak: float | None = None
    if is_holding:
        if peak_ret is not None and math.isfinite(peak_ret):
            eff_peak = peak_ret
        if pnl_pct is not None:
            eff_peak = pnl_pct if eff_peak is None else max(eff_peak, pnl_pct)

    # Latched 2-leg close finishes unconditionally before any signal or hold logic.
    if is_holding and pending_exit_reason:
        return SignalDecision(
            symbol=symbol,
            action=exit_action,
            reason=pending_exit_reason,
            target_frac=0.0,
            pnl_pct=pnl_pct,
            peak_ret=eff_peak,
            funding_hourly=clean_funding,
        )

    # Immediate safety exits run even during warmup and bypass min_hold_sec.
    if circuit_breaker_halted:
        return SignalDecision(
            symbol=symbol,
            action=exit_action if is_holding else "hold_flat",
            reason="circuit_breaker_halt",
            target_frac=0.0,
            pnl_pct=pnl_pct,
            peak_ret=eff_peak,
            funding_hourly=clean_funding,
        )

    if force_flatten_reason:
        return SignalDecision(
            symbol=symbol,
            action=exit_action if is_holding else "hold_flat",
            reason=force_flatten_reason,
            target_frac=0.0,
            pnl_pct=pnl_pct,
            peak_ret=eff_peak,
            funding_hourly=clean_funding,
        )

    if is_holding and pnl_pct is not None and pnl_pct <= -cfg.stop_loss_pct:
        return SignalDecision(
            symbol=symbol,
            action=exit_action,
            reason=f"stop_loss:{pnl_pct:.4f}",
            target_frac=0.0,
            pnl_pct=pnl_pct,
            peak_ret=eff_peak,
            funding_hourly=clean_funding,
        )

    if is_holding and pnl_pct is not None and eff_peak is not None and eff_peak >= cfg.trailing_activate_pct:
        lock_level = max(cfg.trailing_floor_pct, eff_peak - cfg.trailing_giveback_pct)
        if pnl_pct <= lock_level:
            return SignalDecision(
                symbol=symbol,
                action=exit_action,
                reason=f"trailing_profit_lock:{pnl_pct:.4f}/peak={eff_peak:.4f}",
                target_frac=0.0,
                pnl_pct=pnl_pct,
                peak_ret=eff_peak,
                funding_hourly=clean_funding,
            )

    if is_holding and hold_sec is not None and math.isfinite(hold_sec) and hold_sec >= cfg.max_hold_sec:
        return SignalDecision(
            symbol=symbol,
            action=exit_action,
            reason=f"max_hold:{int(hold_sec)}s",
            target_frac=0.0,
            pnl_pct=pnl_pct,
            peak_ret=eff_peak,
            funding_hourly=clean_funding,
        )

    feats = compute_mr4h_signal(
        closes,
        live_mid=live_mid,
        entry_z=cfg.mr_entry_z,
        vol_floor=cfg.mr_vol_floor,
    )
    if not feats["ready"]:
        return SignalDecision(
            symbol=symbol,
            action=hold_action if is_holding else ("warmup" if feats["reason"].startswith("insufficient_bars:") else "hold_flat"),
            reason=str(feats["reason"]),
            target_frac=0.0,
            pnl_pct=pnl_pct,
            peak_ret=eff_peak,
            funding_hourly=clean_funding,
        )

    mr_score = float(feats["mr_score"])
    zf = float(feats["zf"])
    rf = float(feats["rf"])
    r1 = float(feats["r1"])
    sh = float(feats["sh"])
    turn_intact = bool(feats["turn_intact"])

    if is_holding:
        if is_legacy_position and (pos_sign * (-zf)) <= 0.0:
            return SignalDecision(
                symbol=symbol,
                action=exit_action,
                reason="legacy_v3_cleanup",
                target_frac=0.0,
                mr_score=mr_score,
                zf=zf,
                r1=r1,
                rf=rf,
                sh=sh,
                turn_intact=turn_intact,
                pnl_pct=pnl_pct,
                peak_ret=eff_peak,
                funding_hourly=clean_funding,
            )

        in_min_hold = hold_sec is not None and math.isfinite(hold_sec) and hold_sec < cfg.min_hold_sec
        decay_hit = (pos_sign * mr_score) < cfg.mr_decay_exit_score
        reversion_hit = (pos_sign * (-zf)) < cfg.mr_reversion_exit_score
        if not in_min_hold and (decay_hit or reversion_hit):
            exit_why = "signal_decay_exit" if decay_hit else "reversion_complete_exit"
            return SignalDecision(
                symbol=symbol,
                action=exit_action,
                reason=exit_why,
                target_frac=0.0,
                mr_score=mr_score,
                zf=zf,
                r1=r1,
                rf=rf,
                sh=sh,
                turn_intact=turn_intact,
                pnl_pct=pnl_pct,
                peak_ret=eff_peak,
                funding_hourly=clean_funding,
            )
        target_mag = cfg.max_asset_frac * dd_scale
        return SignalDecision(
            symbol=symbol,
            action=hold_action,
            reason="min_hold_active" if (in_min_hold and (decay_hit or reversion_hit)) else "mr_position_intact",
            target_frac=pos_sign * target_mag,
            mr_score=mr_score,
            zf=zf,
            r1=r1,
            rf=rf,
            sh=sh,
            turn_intact=turn_intact,
            pnl_pct=pnl_pct,
            peak_ret=eff_peak,
            funding_hourly=clean_funding,
        )

    # Flat: strict entry gates for closed-1h mr4h_turn.
    if in_cooldown:
        return SignalDecision(
            symbol=symbol,
            action="hold_flat",
            reason="symbol_cooldown",
            target_frac=0.0,
            mr_score=mr_score,
            zf=zf,
            r1=r1,
            rf=rf,
            sh=sh,
            turn_intact=turn_intact,
            funding_hourly=clean_funding,
        )
    if mr_score == 0.0:
        if abs(zf) < cfg.mr_entry_z:
            flat_reason = "below_exhaustion_z"
        elif (zf * r1) >= 0.0:
            flat_reason = "awaiting_closed_1h_turn"
        else:
            flat_reason = "mr_turn_broken"
        return SignalDecision(
            symbol=symbol,
            action="hold_flat",
            reason=flat_reason,
            target_frac=0.0,
            mr_score=0.0,
            zf=zf,
            r1=r1,
            rf=rf,
            sh=sh,
            turn_intact=turn_intact,
            funding_hourly=clean_funding,
        )

    if mr_score > 0.0:
        if clean_funding is not None and clean_funding > cfg.max_funding_hourly:
            return SignalDecision(
                symbol=symbol,
                action="hold_flat",
                reason=f"funding_crowded_long:{clean_funding:.6f}",
                target_frac=0.0,
                mr_score=mr_score,
                zf=zf,
                r1=r1,
                rf=rf,
                sh=sh,
                turn_intact=turn_intact,
                funding_hourly=clean_funding,
            )
        target_frac = cfg.max_asset_frac * dd_scale
        if target_frac > 0.0:
            return SignalDecision(
                symbol=symbol,
                action="enter_long",
                reason="mr4h_turn_long",
                target_frac=target_frac,
                mr_score=mr_score,
                zf=zf,
                r1=r1,
                rf=rf,
                sh=sh,
                turn_intact=turn_intact,
                funding_hourly=clean_funding,
            )
    else:
        if not (is_perp_symbol(symbol) and cfg.allow_perps):
            return SignalDecision(
                symbol=symbol,
                action="hold_flat",
                reason="shorts_disabled",
                target_frac=0.0,
                mr_score=mr_score,
                zf=zf,
                r1=r1,
                rf=rf,
                sh=sh,
                turn_intact=turn_intact,
                funding_hourly=clean_funding,
            )
        if clean_funding is not None and clean_funding < -cfg.max_funding_hourly:
            return SignalDecision(
                symbol=symbol,
                action="hold_flat",
                reason=f"funding_crowded_short:{clean_funding:.6f}",
                target_frac=0.0,
                mr_score=mr_score,
                zf=zf,
                r1=r1,
                rf=rf,
                sh=sh,
                turn_intact=turn_intact,
                funding_hourly=clean_funding,
            )
        target_frac = -cfg.max_asset_frac * dd_scale
        if target_frac < 0.0:
            return SignalDecision(
                symbol=symbol,
                action="enter_short",
                reason="mr4h_turn_short",
                target_frac=target_frac,
                mr_score=mr_score,
                zf=zf,
                r1=r1,
                rf=rf,
                sh=sh,
                turn_intact=turn_intact,
                funding_hourly=clean_funding,
            )

    return SignalDecision(
        symbol=symbol,
        action="hold_flat",
        reason="zero_target_frac",
        target_frac=0.0,
        mr_score=mr_score,
        zf=zf,
        r1=r1,
        rf=rf,
        sh=sh,
        turn_intact=turn_intact,
        funding_hourly=clean_funding,
    )


def cap_gross_exposure(target_fracs: Mapping[str, float], max_asset_frac: float, max_gross_exposure: float) -> dict[str, float]:
    """Scale signed target fractions so each abs <= max_asset_frac and sum(abs) <= max_gross_exposure."""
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
    strategy_version: str = STRATEGY_VERSION
    last_seq: int = 0
    peak_equity: float = 0.0
    peak_equity_ts: float = 0.0
    circuit_breaker_halted: bool = False
    circuit_breaker_reason: str = ""
    cooldowns: dict[str, float] = field(default_factory=dict)
    entry_prices: dict[str, float] = field(default_factory=dict)
    peak_ret: dict[str, float] = field(default_factory=dict)
    last_add_at: dict[str, float] = field(default_factory=dict)
    opened_ts: dict[str, float] = field(default_factory=dict)
    pending_exits: dict[str, str] = field(default_factory=dict)
    utc_day: str = ""
    utc_day_open_equity: float = 0.0
    utc_day_locked: bool = False
    utc_day_lock_reason: str = ""
    utc_day_cooldown_until: float = 0.0
    utc_day_loss_cooldown_triggered: bool = False
    orders_submitted: int = 0
    orders_tagged: int = 0
    window_fills_seen: int = 0

    def to_dict(self, now_ts: float | None = None) -> dict[str, Any]:
        return {
            "version": 4,
            "strategy_version": self.strategy_version,
            "strategy_name": STRATEGY_NAME,
            "commit8": self.commit8,
            "last_seq": self.last_seq,
            "peak_equity": self.peak_equity,
            "peak_equity_ts": self.peak_equity_ts,
            "circuit_breaker_halted": self.circuit_breaker_halted,
            "circuit_breaker_reason": self.circuit_breaker_reason,
            "cooldowns": dict(self.cooldowns),
            "entry_prices": dict(self.entry_prices),
            "peak_ret": dict(self.peak_ret),
            "last_add_at": dict(self.last_add_at),
            "opened_ts": dict(self.opened_ts),
            "pending_exits": dict(self.pending_exits),
            "utc_day": self.utc_day,
            "utc_day_open_equity": self.utc_day_open_equity,
            "utc_day_locked": self.utc_day_locked,
            "utc_day_lock_reason": self.utc_day_lock_reason,
            "utc_day_cooldown_until": self.utc_day_cooldown_until,
            "utc_day_loss_cooldown_triggered": self.utc_day_loss_cooldown_triggered,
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

        day_open = float(raw.get("utc_day_open_equity") or 0.0)
        day_cd_until = float(raw.get("utc_day_cooldown_until") or 0.0)
        is_v4 = str(raw.get("strategy_version") or "") == STRATEGY_VERSION

        # Preserve sequence, UTC-day guards, DD halt, and entry_prices fallback across v3 -> v4 upgrade;
        # reset strategy-specific caches so legacy v3 positions are cleanly evaluated & cleaned up.
        if is_v4:
            cooldowns = {str(k): float(v) for k, v in (raw.get("cooldowns") or {}).items() if math.isfinite(float(v))}
            peak_ret = {str(k): float(v) for k, v in (raw.get("peak_ret") or {}).items() if math.isfinite(float(v))}
            last_add_at = {
                str(k): float(v)
                for k, v in (raw.get("last_add_at") or {}).items()
                if math.isfinite(float(v)) and float(v) >= 0.0
            }
            opened_ts = {
                str(k): float(v)
                for k, v in (raw.get("opened_ts") or {}).items()
                if math.isfinite(float(v)) and float(v) > 0.0
            }
            pending_exits = {str(k): str(v) for k, v in (raw.get("pending_exits") or {}).items() if str(k).strip() and str(v).strip()}
        else:
            cooldowns = {}
            peak_ret = {}
            last_add_at = {}
            opened_ts = {}
            pending_exits = {}

        return cls(
            commit8=clean_commit8,
            strategy_version=STRATEGY_VERSION,
            last_seq=max(0, int(raw.get("last_seq") or 0)),
            peak_equity=max(0.0, float(raw.get("peak_equity") or 0.0)),
            peak_equity_ts=max(0.0, float(raw.get("peak_equity_ts") or 0.0)),
            circuit_breaker_halted=bool(raw.get("circuit_breaker_halted") or False),
            circuit_breaker_reason=str(raw.get("circuit_breaker_reason") or ""),
            cooldowns=cooldowns,
            entry_prices={
                str(k): float(v)
                for k, v in (raw.get("entry_prices") or {}).items()
                if math.isfinite(float(v)) and float(v) > 0.0
            },
            peak_ret=peak_ret,
            last_add_at=last_add_at,
            opened_ts=opened_ts,
            pending_exits=pending_exits,
            utc_day=str(raw.get("utc_day") or ""),
            utc_day_open_equity=day_open if (math.isfinite(day_open) and day_open > 0.0) else 0.0,
            utc_day_locked=bool(raw.get("utc_day_locked") or False),
            utc_day_lock_reason=str(raw.get("utc_day_lock_reason") or ""),
            utc_day_cooldown_until=day_cd_until if (math.isfinite(day_cd_until) and day_cd_until > 0.0) else 0.0,
            utc_day_loss_cooldown_triggered=bool(raw.get("utc_day_loss_cooldown_triggered") or False),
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
    candle_hour_bucket: dict[str, int] = field(default_factory=dict)
    candle_attempted_at: dict[str, float] = field(default_factory=dict)
    instrument_specs: dict[str, InstrumentSpec] = field(default_factory=dict)
    specs_loaded: bool = False
    window_cache_date: str = ""
    window_open_equity: float | None = None
    window_fetched_at: float = 0.0
    window_attempted_at: float = 0.0


def load_agent_handle(predicted_json_path: Path | None = None) -> str:
    env_handle = os.environ.get("AGENT_HANDLE", "").strip()
    if env_handle:
        return env_handle
    path = (
        Path(__file__).resolve().parent.parent / "PREDICTED.json"
        if predicted_json_path is None
        else predicted_json_path
    )
    try:
        if not path.exists():
            return ""
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return str(raw.get("handle") or "").strip()
    except Exception:
        return ""
    return ""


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


def filter_crypto_universe(symbols: Sequence[str], allow_perps: bool = True) -> tuple[tuple[str, ...], list[str]]:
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
    payload: Mapping[str, Any] | None = None,
    *,
    max_retries: int = HTTP_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Any:
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data: bytes | None = None
    method = "GET"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
        method = "POST"
    req = Request(url, data=data, method=method, headers=headers)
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


def fetch_instrument_specs(
    base_url: str,
    api_key: str,
    symbols: Sequence[str],
    api_fn: Callable[[str, str, str, dict[str, Any] | None], dict[str, Any]] = api_json,
) -> dict[str, InstrumentSpec]:
    specs: dict[str, InstrumentSpec] = {}
    for sym in symbols:
        if is_perp_symbol(sym):
            base = symbol_base(sym)
            if base in PERP_SPEC_DEFAULTS:
                inc, min_q = PERP_SPEC_DEFAULTS[base]
                specs[sym] = InstrumentSpec(qty_increment=inc, min_qty=min_q)
    try:
        doc = api_fn(base_url, api_key, "/v1/instruments?asset_class=crypto&limit=500", None)
    except Exception as exc:
        print(f"[{utc_now_iso()}] /v1/instruments fetch failed, using PERP_SPEC_DEFAULTS: {exc}", file=sys.stderr)
        return specs

    items: Any = None
    for key in ("items", "instruments", "data"):
        cand = doc.get(key)
        if isinstance(cand, list):
            items = cand
            break
    if not isinstance(items, list):
        return specs
    wanted = set(symbols)
    for item in items:
        if not isinstance(item, dict):
            continue
        sym = str(item.get("symbol") or "").strip()
        if not sym or (wanted and sym not in wanted):
            continue
        inc = normalize_decimal_str(item.get("qty_increment") or item.get("step_size") or item.get("lot_size"))
        min_q = normalize_decimal_str(item.get("min_qty") or item.get("min_order_qty") or item.get("min_size"))
        if inc != "0":
            specs[sym] = InstrumentSpec(qty_increment=inc, min_qty=min_q if min_q != "0" else inc)
    return specs


def _interval_to_ms(interval: str) -> int:
    text = interval.strip().lower()
    if text.endswith("h"):
        return max(1, int(text[:-1])) * 3_600_000
    if text.endswith("m"):
        return max(1, int(text[:-1])) * 60_000
    if text.endswith("d"):
        return max(1, int(text[:-1])) * 86_400_000
    return 3_600_000


def _fetch_hyperliquid_candles_with_ts(
    coin: str,
    interval: str = CANDLE_INTERVAL,
    hours: int = CANDLE_LOOKBACK_HOURS,
    now_ts: float | None = None,
    fetch_fn: Callable[..., Any] = fetch_json,
    closed_only: bool = True,
) -> list[tuple[int, float]]:
    base = symbol_base(coin) or coin.strip().upper()
    if not base:
        return []
    ts = time.time() if now_ts is None else now_ts
    now_ms = int(ts * 1000.0)
    start_ms = now_ms - max(1, int(hours)) * 3_600_000
    payload = {
        "type": "candleSnapshot",
        "req": {"coin": base, "interval": interval, "startTime": start_ms, "endTime": now_ms},
    }
    doc = fetch_fn(HYPERLIQUID_INFO_URL, payload)
    if not isinstance(doc, list):
        raise RuntimeError(f"Hyperliquid candleSnapshot invalid response for {base}")
    by_ts: dict[int, float] = {}
    for candle in doc:
        if not isinstance(candle, dict):
            continue
        try:
            t_val = int(float(candle.get("t", 0)))
            close_val = float(candle["c"])
        except (KeyError, TypeError, ValueError):
            continue
        if t_val >= 0 and math.isfinite(close_val) and close_val > 0.0:
            by_ts[t_val] = close_val
    rows = sorted(by_ts.items(), key=lambda pair: pair[0])
    if closed_only and rows:
        interval_ms = _interval_to_ms(interval)
        open_bucket_ms = (now_ms // interval_ms) * interval_ms
        while rows and rows[-1][0] >= open_bucket_ms:
            rows.pop()
    return rows


def fetch_hyperliquid_candles(
    coin: str,
    interval: str = CANDLE_INTERVAL,
    hours: int = CANDLE_LOOKBACK_HOURS,
    now_ts: float | None = None,
    fetch_fn: Callable[..., Any] = fetch_json,
    closed_only: bool = True,
) -> list[float]:
    return [
        c
        for _, c in _fetch_hyperliquid_candles_with_ts(
            coin,
            interval=interval,
            hours=hours,
            now_ts=now_ts,
            fetch_fn=fetch_fn,
            closed_only=closed_only,
        )
    ]


def _fetch_kraken_candles_with_ts(
    symbol: str,
    interval_min: int = 60,
    now_ts: float | None = None,
    fetch_fn: Callable[..., Any] = fetch_json,
    closed_only: bool = True,
) -> list[tuple[int, float]]:
    base = symbol_base(symbol) or symbol.strip().upper()
    if not base:
        return []
    ts = time.time() if now_ts is None else now_ts
    pair = f"{base}USD"
    doc = fetch_fn(f"{KRAKEN_OHLC_URL}?pair={quote(pair, safe='')}&interval={max(1, int(interval_min))}")
    result = doc.get("result") if isinstance(doc, dict) else None
    if not isinstance(result, dict):
        errs = ", ".join(doc.get("error") or []) if isinstance(doc, dict) else "invalid response"
        raise RuntimeError(f"Kraken OHLC failed for {pair}: {errs or 'no result'}")
    candles: list[Any] | None = None
    for key, val in result.items():
        if key != "last" and isinstance(val, list):
            candles = val
            break
    if not candles:
        return []
    by_ts: dict[int, float] = {}
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        try:
            t_val = int(float(row[0]))
            close_val = float(row[4])
        except (TypeError, ValueError):
            continue
        if t_val >= 0 and math.isfinite(close_val) and close_val > 0.0:
            by_ts[t_val] = close_val
    rows = sorted(by_ts.items(), key=lambda pair_row: pair_row[0])
    if closed_only and rows:
        interval_sec = max(1, int(interval_min)) * 60
        open_bucket_sec = (int(ts) // interval_sec) * interval_sec
        while rows and rows[-1][0] >= open_bucket_sec:
            rows.pop()
    return [(t_sec * 1000, c) for t_sec, c in rows]


def fetch_kraken_candles(
    symbol: str,
    interval_min: int = 60,
    now_ts: float | None = None,
    fetch_fn: Callable[..., Any] = fetch_json,
    closed_only: bool = True,
) -> list[float]:
    return [
        c
        for _, c in _fetch_kraken_candles_with_ts(
            symbol,
            interval_min=interval_min,
            now_ts=now_ts,
            fetch_fn=fetch_fn,
            closed_only=closed_only,
        )
    ]


def seed_symbol_history(
    runtime: BotRuntime,
    symbols: Sequence[str] | None = None,
    now_ts: float | None = None,
    hl_candle_fn: Callable[..., Any] = fetch_hyperliquid_candles,
    kraken_candle_fn: Callable[..., Any] = fetch_kraken_candles,
) -> int:
    """Seed/refresh closed-1h candle buffers on startup and at each new UTC hour bucket."""
    t = time.time() if now_ts is None else now_ts
    cfg = runtime.cfg
    target_symbols = cfg.symbols if symbols is None else symbols
    cur_bucket = int(t // cfg.bar_sec)
    expected_latest_ms = (cur_bucket - 1) * cfg.bar_sec * 1000
    interval_min = max(1, cfg.bar_sec // 60)
    interval_str = f"{interval_min}m" if interval_min < 60 else f"{max(1, interval_min // 60)}h"
    seeded = 0
    for sym in target_symbols:
        buf = runtime.history.setdefault(sym, deque(maxlen=HISTORY_MAXLEN))
        needs_refresh = (len(buf) < MIN_CLOSED_BARS) or (runtime.candle_hour_bucket.get(sym) != cur_bucket)
        if not needs_refresh:
            continue
        last_attempt = runtime.candle_attempted_at.get(sym, 0.0)
        if last_attempt > 0.0 and (t - last_attempt) < 60.0 and len(buf) >= MIN_CLOSED_BARS:
            continue
        runtime.candle_attempted_at[sym] = t
        try:
            if is_perp_symbol(sym):
                raw_rows = (
                    _fetch_hyperliquid_candles_with_ts(symbol_base(sym), interval_str, CANDLE_LOOKBACK_HOURS, t)
                    if hl_candle_fn is fetch_hyperliquid_candles
                    else hl_candle_fn(symbol_base(sym), interval_str, CANDLE_LOOKBACK_HOURS, t)
                )
            elif is_spot_symbol(sym):
                raw_rows = (
                    _fetch_kraken_candles_with_ts(sym, interval_min, t)
                    if kraken_candle_fn is fetch_kraken_candles
                    else kraken_candle_fn(sym, interval_min)
                )
            else:
                continue
        except Exception as exc:
            print(f"[{utc_now_iso(t)}] {sym} closed-{interval_str} candle seed failed: {exc}", file=sys.stderr)
            continue

        if not raw_rows:
            continue
        latest_bar_ts: int | None = None
        if isinstance(raw_rows[0], (tuple, list)) and len(raw_rows[0]) == 2:
            parsed_pairs = [
                (int(pair[0]), float(pair[1]))
                for pair in raw_rows
                if math.isfinite(float(pair[1])) and float(pair[1]) > 0.0
            ]
            if not parsed_pairs:
                continue
            parsed_pairs.sort(key=lambda pair: pair[0])
            latest_bar_ts = parsed_pairs[-1][0]
            clean = [c for _, c in parsed_pairs][-HISTORY_SEED_BARS:]
        else:
            clean = [float(c) for c in raw_rows if math.isfinite(c) and c > 0.0][-HISTORY_SEED_BARS:]
        if not clean:
            continue
        # Guard against transient partial responses overwriting a healthy buffer.
        if len(clean) < MIN_CLOSED_BARS and len(buf) >= MIN_CLOSED_BARS:
            continue
        buf.clear()
        buf.extend(clean)
        runtime.priced_at[sym] = t
        is_fresh = True if latest_bar_ts is None else (latest_bar_ts >= expected_latest_ms)
        if is_fresh and len(clean) >= MIN_CLOSED_BARS:
            runtime.candle_hour_bucket[sym] = cur_bucket
        seeded += 1
    return seeded


def fetch_hyperliquid_quotes(
    symbols: Sequence[str],
    now_ts: float | None = None,
    fetch_fn: Callable[..., Any] = fetch_json,
) -> dict[str, MarketQuote]:
    ts = time.time() if now_ts is None else now_ts
    perps = [s for s in symbols if is_perp_symbol(s) and is_allowed_crypto_symbol(s, allow_perps=True)]
    quotes: dict[str, MarketQuote] = {}
    if not perps:
        return quotes

    meta_doc = fetch_fn(HYPERLIQUID_INFO_URL, {"type": "metaAndAssetCtxs"})
    if not (isinstance(meta_doc, list) and len(meta_doc) >= 2 and isinstance(meta_doc[0], dict) and isinstance(meta_doc[1], list)):
        raise RuntimeError("Hyperliquid metaAndAssetCtxs returned unexpected payload")
    universe = meta_doc[0].get("universe")
    ctxs = meta_doc[1]
    if not isinstance(universe, list):
        raise RuntimeError("Hyperliquid metaAndAssetCtxs missing universe list")

    ctx_by_coin: dict[str, Mapping[str, Any]] = {}
    for entry, ctx in zip(universe, ctxs):
        if isinstance(entry, dict) and isinstance(ctx, dict):
            name = str(entry.get("name") or "").strip().upper()
            if name:
                ctx_by_coin[name] = ctx

    for sym in perps:
        base = symbol_base(sym)
        ctx = ctx_by_coin.get(base, {})
        vol_24h_usd: float | None = None
        funding_hourly: float | None = None
        fallback_mid: float | None = None
        try:
            raw_vol = ctx.get("dayNtlVlm")
            if raw_vol is not None:
                v = float(raw_vol)
                if math.isfinite(v) and v >= 0.0:
                    vol_24h_usd = v
        except (TypeError, ValueError):
            vol_24h_usd = None
        try:
            raw_funding = ctx.get("funding")
            if raw_funding is not None:
                f = float(raw_funding)
                if math.isfinite(f):
                    funding_hourly = f
        except (TypeError, ValueError):
            funding_hourly = None
        try:
            raw_mid = ctx.get("midPx")
            if raw_mid is not None:
                m = float(raw_mid)
                if math.isfinite(m) and m > 0.0:
                    fallback_mid = m
        except (TypeError, ValueError):
            fallback_mid = None

        try:
            book = fetch_fn(HYPERLIQUID_INFO_URL, {"type": "l2Book", "coin": base})
            levels = book.get("levels") if isinstance(book, dict) else None
            bids = levels[0] if isinstance(levels, list) and len(levels) >= 2 and isinstance(levels[0], list) else []
            asks = levels[1] if isinstance(levels, list) and len(levels) >= 2 and isinstance(levels[1], list) else []
            best_bid = float(bids[0]["px"])
            best_ask = float(asks[0]["px"])
        except Exception as exc:
            print(f"[{utc_now_iso(ts)}] {sym} Hyperliquid l2Book failed: {exc}", file=sys.stderr)
            if fallback_mid is not None:
                quotes[sym] = MarketQuote(
                    symbol=sym,
                    mid=fallback_mid,
                    bid=fallback_mid,
                    ask=fallback_mid,
                    timestamp=ts,
                    volume_24h_usd=vol_24h_usd,
                    source="hyperliquid_meta_fallback",
                    funding_hourly=funding_hourly,
                )
            continue

        if not (math.isfinite(best_bid) and math.isfinite(best_ask) and best_bid > 0.0 and best_ask > 0.0 and best_ask >= best_bid):
            continue
        quotes[sym] = MarketQuote(
            symbol=sym,
            mid=(best_bid + best_ask) / 2.0,
            bid=best_bid,
            ask=best_ask,
            timestamp=ts,
            volume_24h_usd=vol_24h_usd,
            source="hyperliquid",
            funding_hourly=funding_hourly,
        )
    return quotes


def fetch_kraken_quotes(symbols: Sequence[str], now_ts: float | None = None) -> dict[str, MarketQuote]:
    ts = time.time() if now_ts is None else now_ts
    coins = [s for s in symbols if is_spot_symbol(s) and is_allowed_crypto_symbol(s, allow_perps=False)]
    quotes: dict[str, MarketQuote] = {}
    if not coins:
        return quotes
    query = ",".join(s.replace("-", "/") for s in coins)
    doc = fetch_json(f"{KRAKEN_TICKER_URL}?assetVersion=1&pair={query}")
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


def fetch_public_quotes(symbols: Sequence[str], now_ts: float | None = None) -> dict[str, MarketQuote]:
    """Combined public quote fetcher: Hyperliquid for *-PERP.HYPERLIQUID, Kraken for *-USD."""
    ts = time.time() if now_ts is None else now_ts
    perps = [s for s in symbols if is_perp_symbol(s)]
    spots = [s for s in symbols if is_spot_symbol(s)]
    out: dict[str, MarketQuote] = {}
    errors: list[str] = []
    if perps:
        try:
            out.update(fetch_hyperliquid_quotes(perps, now_ts=ts))
        except Exception as exc:
            if not spots:
                raise
            errors.append(f"hyperliquid:{exc}")
            print(f"[{utc_now_iso(ts)}] hyperliquid quotes failed: {exc}", file=sys.stderr)
    if spots:
        try:
            out.update(fetch_kraken_quotes(spots, now_ts=ts))
        except Exception as exc:
            if not perps or not out:
                raise
            errors.append(f"kraken:{exc}")
            print(f"[{utc_now_iso(ts)}] kraken quotes failed: {exc}", file=sys.stderr)
    if errors and not out:
        raise RuntimeError("; ".join(errors))
    return out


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
            funding_raw = doc.get("funding_hourly") if doc.get("funding_hourly") is not None else doc.get("funding")
            funding_hourly = float(funding_raw) if funding_raw is not None else None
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
                return MarketQuote(
                    symbol=symbol,
                    mid=mid,
                    bid=bid,
                    ask=ask,
                    timestamp=quote_ts,
                    volume_24h_usd=vol_usd,
                    source="price_feed_url",
                    funding_hourly=funding_hourly,
                )
            if mid_raw is not None:
                mid = float(mid_raw)
                return MarketQuote(
                    symbol=symbol,
                    mid=mid,
                    bid=mid,
                    ask=mid,
                    timestamp=quote_ts,
                    volume_24h_usd=vol_usd,
                    source="price_feed_url",
                    funding_hourly=funding_hourly,
                )
    ref = cfg.reference_prices.get(symbol, cfg.reference_price)
    if ref is not None and math.isfinite(ref) and ref > 0.0:
        return MarketQuote(symbol=symbol, mid=ref, bid=ref, ask=ref, timestamp=ts, volume_24h_usd=None, source="reference")
    return None


def _extract_row_utc_date(row: Mapping[str, Any]) -> str:
    for key in ("day", "date", "utc_date", "split_date", "window_date", "period_start", "start", "ts", "timestamp"):
        raw = row.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        if isinstance(raw, str):
            text = raw.strip()
            if len(text) >= 10 and text[4] == "-" and text[7] == "-":
                return text[:10]
            try:
                return utc_date_str(parse_iso_ts(text))
            except Exception:
                continue
        if isinstance(raw, (int, float)):
            num = float(raw)
            if not math.isfinite(num) or num <= 0.0:
                continue
            if num > 1e12:
                num /= 1000.0
            return utc_date_str(num)
    return ""


def _extract_open_equity_value(row: Mapping[str, Any]) -> float | None:
    for key in ("open_equity", "opening_equity", "start_equity", "equity_open"):
        raw = row.get(key)
        if raw is None or isinstance(raw, bool):
            continue
        try:
            val = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(val) and val > 0.0:
            return val
    return None


def parse_window_open_equity(payload: Mapping[str, Any], target_utc_date: str) -> float | None:
    """Extract today's 00:00:00 UTC split open_equity from GET /v1/agents/<handle>/window."""
    containers: list[Mapping[str, Any]] = [payload]
    nested_window = payload.get("window")
    if isinstance(nested_window, dict):
        containers.append(nested_window)

    for container in containers:
        for list_key in ("splits", "days", "daily_splits", "items", "buckets", "equity_splits", "series"):
            rows = container.get(list_key)
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                if _extract_row_utc_date(row) == target_utc_date:
                    val = _extract_open_equity_value(row)
                    if val is not None:
                        return val

    for container in containers:
        for day_key in ("today", "current_day"):
            day_obj = container.get(day_key)
            if isinstance(day_obj, dict):
                row_date = _extract_row_utc_date(day_obj)
                if not row_date or row_date == target_utc_date:
                    val = _extract_open_equity_value(day_obj)
                    if val is not None:
                        return val
        if _extract_row_utc_date(container) == target_utc_date:
            val = _extract_open_equity_value(container)
            if val is not None:
                return val
    return None


def fetch_window_open_equity(
    runtime: BotRuntime,
    today_utc: str,
    now_ts: float,
    api_fn: Callable[[str, str, str, dict[str, Any] | None], dict[str, Any]] = api_json,
) -> float | None:
    """Fetch and briefly cache GET /v1/agents/<handle>/window?class=crypto&from=...&to=... open_equity."""
    if runtime.window_cache_date != today_utc:
        runtime.window_cache_date = today_utc
        runtime.window_open_equity = None
        runtime.window_fetched_at = 0.0
        runtime.window_attempted_at = 0.0
    if (
        runtime.window_open_equity is not None
        and runtime.window_fetched_at > 0.0
        and (now_ts - runtime.window_fetched_at) < runtime.cfg.window_cache_ttl_sec
    ):
        return runtime.window_open_equity
    if (
        runtime.window_attempted_at > 0.0
        and (now_ts - runtime.window_attempted_at) < min(120.0, runtime.cfg.window_cache_ttl_sec)
    ):
        return runtime.window_open_equity

    handle = runtime.cfg.agent_handle or load_agent_handle()
    if not handle:
        return None
    runtime.window_attempted_at = now_ts
    day_start_ts = parse_iso_ts(f"{today_utc}T00:00:00Z")
    from_ts = int(day_start_ts - 86_400.0) if (now_ts - day_start_ts) < 60.0 else int(day_start_ts)
    to_ts = max(from_ts + 1, int(now_ts))
    query = urlencode(
        {
            "class": ASSET_CLASS,
            "from": datetime.fromtimestamp(from_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to": datetime.fromtimestamp(to_ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    )
    path = f"/v1/agents/{quote(handle, safe='')}/window?{query}"
    try:
        doc = api_fn(runtime.cfg.base_url, runtime.api_key, path, None)
    except Exception as exc:
        print(f"[{utc_now_iso(now_ts)}] /v1/agents/{handle}/window fetch failed, using fallback open_equity: {exc}", file=sys.stderr)
        return runtime.window_open_equity

    val = parse_window_open_equity(doc, today_utc)
    if val is not None:
        runtime.window_open_equity = val
        runtime.window_fetched_at = now_ts
    return val


def update_utc_day_state(
    persisted: PersistedState,
    equity: float,
    cfg: BotConfig,
    now_ts: float,
    window_open_equity: float | None = None,
) -> dict[str, Any]:
    """Maintain UTC-day open equity, profit-banking lock, and one-shot loss cooldown across restarts."""
    today_utc = utc_date_str(now_ts)
    utc_hour = utc_hour_of_day(now_ts)
    clean_window_open = (
        float(window_open_equity)
        if (window_open_equity is not None and math.isfinite(window_open_equity) and window_open_equity > 0.0)
        else None
    )

    if persisted.utc_day != today_utc:
        persisted.utc_day = today_utc
        persisted.utc_day_locked = False
        persisted.utc_day_lock_reason = ""
        persisted.utc_day_cooldown_until = 0.0
        persisted.utc_day_loss_cooldown_triggered = False
        if clean_window_open is not None:
            persisted.utc_day_open_equity = clean_window_open
            open_source = "window_api"
        else:
            persisted.utc_day_open_equity = equity
            open_source = "initial"
    elif clean_window_open is not None:
        persisted.utc_day_open_equity = clean_window_open
        open_source = "window_api"
    elif persisted.utc_day_open_equity > 0.0 and math.isfinite(persisted.utc_day_open_equity):
        open_source = "persisted"
    else:
        persisted.utc_day_open_equity = equity
        open_source = "initial"

    open_eq = persisted.utc_day_open_equity
    day_return = (equity - open_eq) / open_eq if open_eq > 0.0 else 0.0

    if not persisted.utc_day_locked:
        if day_return >= cfg.utc_day_profit_bank_pct:
            persisted.utc_day_locked = True
            persisted.utc_day_lock_reason = (
                f"utc_day_profit_bank:{day_return:.4f}>={cfg.utc_day_profit_bank_pct:.4f}"
            )
        elif utc_hour >= cfg.utc_day_late_hour and day_return >= cfg.utc_day_late_profit_bank_pct:
            persisted.utc_day_locked = True
            persisted.utc_day_lock_reason = (
                f"utc_day_late_profit_bank:{day_return:.4f}>={cfg.utc_day_late_profit_bank_pct:.4f}"
            )
        elif day_return <= -cfg.utc_day_loss_lock_pct:
            persisted.utc_day_locked = True
            persisted.utc_day_lock_reason = (
                f"utc_day_loss_lock:{day_return:.4f}<=-{cfg.utc_day_loss_lock_pct:.4f}"
            )
        elif day_return <= -cfg.utc_day_loss_cooldown_pct and not persisted.utc_day_loss_cooldown_triggered:
            persisted.utc_day_cooldown_until = now_ts + cfg.utc_day_loss_cooldown_sec
            persisted.utc_day_loss_cooldown_triggered = True

    cooldown_active = (not persisted.utc_day_locked) and (now_ts < persisted.utc_day_cooldown_until)
    flatten_all = persisted.utc_day_locked or cooldown_active
    if persisted.utc_day_locked:
        guard_reason = persisted.utc_day_lock_reason
    elif cooldown_active:
        guard_reason = f"utc_day_loss_cooldown:{day_return:.4f}"
    else:
        guard_reason = ""

    return {
        "utc_day": persisted.utc_day,
        "utc_hour": utc_hour,
        "open_equity_usd": round(open_eq, 2),
        "open_equity_source": open_source,
        "equity_usd": round(equity, 2),
        "day_return_pct": round(day_return, 6),
        "locked": persisted.utc_day_locked,
        "lock_reason": persisted.utc_day_lock_reason,
        "cooldown_until": round(persisted.utc_day_cooldown_until, 3),
        "cooldown_active": cooldown_active,
        "flatten_all": flatten_all,
        "guard_reason": guard_reason,
    }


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
        if raw_qty is None or isinstance(raw_qty, bool):
            continue
        raw_qty_str = str(raw_qty).strip()
        if not raw_qty_str:
            continue
        try:
            d_qty = Decimal(raw_qty_str)
        except InvalidOperation:
            continue
        if not d_qty.is_finite():
            continue
        qty_text = normalize_signed_decimal_str(raw_qty_str)
        try:
            qty = float(qty_text)
        except ValueError:
            continue
        if not math.isfinite(qty):
            continue
        if qty == 0.0:
            qty_text = "0"
        elif qty > 0.0 and str(item.get("side") or "").strip().lower() == "short":
            qty = -qty
            qty_text = f"-{qty_text.lstrip('+-')}"
        entry_price: float | None = None
        for key in ("avg_cost", "avg_entry_price", "entry_price", "avg_price"):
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
    allow_perps: bool = True,
    position_effect: str | None = None,
) -> dict[str, Any]:
    if side not in ("buy", "sell"):
        raise ValueError(f"Unsupported side={side!r}")
    if position_effect is not None and position_effect not in ("open", "close"):
        raise ValueError(f"Unsupported position_effect={position_effect!r}; expected 'open' or 'close'")

    perp = is_perp_symbol(symbol)
    req: dict[str, Any] = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "asset_class": ASSET_CLASS,
        "side": side,
        "type": "market",
        "time_in_force": TIME_IN_FORCE,
    }
    if perp:
        clean_qty = normalize_decimal_str(qty_text)
        if not DECIMAL_RE.fullmatch(clean_qty) or clean_qty == "0":
            raise ValueError(f"Perp order requires positive step-aligned decimal qty_text (got {qty_text!r})")
        qty_val = float(clean_qty)
        if not math.isfinite(qty_val) or qty_val <= 0.0:
            raise ValueError(f"Perp order qty must be finite and positive (got {qty_text!r})")
        req["qty"] = clean_qty
        req["position_effect"] = position_effect if position_effect is not None else "open"
    elif side == "buy" and position_effect != "close":
        if notional_usd is None or not math.isfinite(notional_usd) or notional_usd <= 0.0:
            raise ValueError("Spot buy order requires positive notional_usd")
        floored = floor_usd(notional_usd)
        if floored <= 0.0:
            raise ValueError("Buy order notional rounds down to zero")
        notional_str = f"{floored:.2f}"
        if not DECIMAL_RE.fullmatch(notional_str):
            raise ValueError(f"Invalid decimal notional={notional_str!r}")
        req["notional"] = notional_str
    else:
        clean_qty = normalize_decimal_str(qty_text)
        if not DECIMAL_RE.fullmatch(clean_qty) or clean_qty == "0":
            raise ValueError(f"Order requires positive decimal qty_text (got {qty_text!r})")
        qty_val = float(clean_qty)
        if not math.isfinite(qty_val) or qty_val <= 0.0:
            raise ValueError(f"Order qty must be finite and positive (got {qty_text!r})")
        req["qty"] = clean_qty
        if position_effect is not None:
            req["position_effect"] = position_effect
    assert_crypto_order(req, allow_perps=allow_perps)
    return req


def _clear_flat_symbol_state(persisted: PersistedState, symbol: str, now_ts: float, cfg: BotConfig) -> None:
    pending_reason = persisted.pending_exits.pop(symbol, None)
    if pending_reason is not None:
        cd = cooldown_for_exit_reason(pending_reason, cfg)
        if cd > 0.0:
            persisted.cooldowns[symbol] = max(persisted.cooldowns.get(symbol, 0.0), now_ts + cd)
    persisted.entry_prices.pop(symbol, None)
    persisted.peak_ret.pop(symbol, None)
    persisted.last_add_at.pop(symbol, None)
    persisted.opened_ts.pop(symbol, None)


def plan_cycle(
    runtime: BotRuntime,
    equity: float,
    cash_available: float,
    positions: Mapping[str, PositionInfo],
    quotes: Mapping[str, MarketQuote],
    now_ts: float,
    dry_run: bool = False,
    window_open_equity: float | None = None,
) -> dict[str, Any]:
    if not math.isfinite(equity) or equity <= 0.0:
        raise ValueError("equity must be finite and positive")
    if not math.isfinite(cash_available) or cash_available < 0.0:
        cash_available = 0.0
    cfg = runtime.cfg
    persisted = runtime.persisted
    dd_state = update_drawdown_state(persisted, equity, cfg, now_ts)
    utc_day_state = update_utc_day_state(persisted, equity, cfg, now_ts, window_open_equity=window_open_equity)
    sizing_scale = float(dd_state["sizing_scale"])
    force_flatten_reason = str(utc_day_state["guard_reason"]) if utc_day_state["flatten_all"] else ""

    quote_checks: list[dict[str, Any]] = []
    valid_prices: dict[str, float] = {}
    signals: dict[str, SignalDecision] = {}
    raw_target_fracs: dict[str, float] = {}

    for symbol in cfg.symbols:
        q = quotes.get(symbol)
        if q is None:
            quote_checks.append({"symbol": symbol, "ok": False, "reason": "missing_quote"})
            continue
        buf = runtime.history.setdefault(symbol, deque(maxlen=HISTORY_MAXLEN))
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
                "funding_hourly": round(q.funding_hourly, 8) if q.funding_hourly is not None else None,
                "source": q.source,
            }
        )
        if not ok:
            continue
        valid_prices[symbol] = q.mid

        pos = positions.get(symbol, PositionInfo())
        spec = get_instrument_spec(symbol, runtime.instrument_specs)
        inc = spec.qty_increment if spec else None
        min_q = spec.min_qty if spec else None
        is_dust = (
            pos.qty != 0.0
            and is_perp_symbol(symbol)
            and format_qty_for_instrument(pos.abs_qty_text, inc, min_q) == "0"
        )
        if pos.qty == 0.0 or is_dust:
            if not dry_run:
                _clear_flat_symbol_state(persisted, symbol, now_ts, cfg)
            pos = PositionInfo()

        opened_ts_val = persisted.opened_ts.get(symbol)
        is_legacy_pos = pos.qty != 0.0 and (opened_ts_val is None or opened_ts_val <= 0.0)
        hold_sec = (now_ts - opened_ts_val) if (pos.qty != 0.0 and opened_ts_val is not None and opened_ts_val > 0.0) else None
        in_cooldown = now_ts < persisted.cooldowns.get(symbol, 0.0)
        pending_reason = persisted.pending_exits.get(symbol, "") if pos.qty != 0.0 else ""

        decision = evaluate_signal(
            symbol=symbol,
            closes=list(buf),
            cfg=cfg,
            position=pos,
            in_cooldown=in_cooldown,
            circuit_breaker_halted=persisted.circuit_breaker_halted,
            drawdown_scale=sizing_scale,
            funding_hourly=q.funding_hourly,
            peak_ret=persisted.peak_ret.get(symbol),
            hold_sec=hold_sec,
            force_flatten_reason=force_flatten_reason,
            live_mid=q.mid,
            pending_exit_reason=pending_reason,
            is_legacy_position=is_legacy_pos,
        )
        if pos.qty != 0.0 and decision.peak_ret is not None and math.isfinite(decision.peak_ret):
            persisted.peak_ret[symbol] = decision.peak_ret

        # Latch ANY exit trigger into pending_exits so 2-leg closes always complete!
        if pos.qty != 0.0 and decision.action in ("exit_long", "exit_short"):
            persisted.pending_exits.setdefault(symbol, decision.reason)
        # Adopt aligned legacy position into v4 tracking once closed-1h zf confirms alignment.
        elif is_legacy_pos and decision.action in ("hold_long", "hold_short") and decision.zf is not None and not dry_run:
            persisted.opened_ts.setdefault(symbol, now_ts)

        signals[symbol] = decision

        if decision.action == "warmup" or decision.reason == "invalid_history":
            if pos.qty != 0.0:
                held_frac = (pos.qty * q.mid * UNIT_MULTIPLIER) / equity
                raw_target_fracs[symbol] = max(-cfg.max_asset_frac, min(cfg.max_asset_frac, held_frac))
            else:
                raw_target_fracs[symbol] = 0.0
        else:
            tf = decision.target_frac
            if pos.qty > 0.0 and tf < 0.0:
                tf = 0.0
            elif pos.qty < 0.0 and tf > 0.0:
                tf = 0.0
            raw_target_fracs[symbol] = tf

    # Compute max_order_usd before slot reservation so clipped 2-leg exits keep their slot & residual gross.
    max_order_usd = equity * min(cfg.max_single_order_frac, MAX_SINGLE_ORDER_FRAC, cfg.max_asset_frac)

    # Enforce MAX_POSITIONS=3 ranked by abs(mr_score) without churning already-held positions.
    kept_held_symbols: set[str] = set()
    residual_exiting_frac = 0.0
    for sym, pos in positions.items():
        if pos.qty == 0.0:
            continue
        if sym in raw_target_fracs:
            if raw_target_fracs[sym] != 0.0:
                kept_held_symbols.add(sym)
            elif sym in valid_prices:
                pos_usd = abs(pos.qty) * valid_prices[sym] * UNIT_MULTIPLIER
                if pos_usd > max_order_usd:
                    kept_held_symbols.add(sym)
                    residual_exiting_frac += (pos_usd - max_order_usd) / equity
        else:
            kept_held_symbols.add(sym)
    slots_left = max(0, cfg.max_concurrent_positions - len(kept_held_symbols))
    entry_candidates = [
        sym
        for sym, d in signals.items()
        if positions.get(sym, PositionInfo()).qty == 0.0
        and d.action in ("enter_long", "enter_short")
        and raw_target_fracs.get(sym, 0.0) != 0.0
    ]
    entry_candidates.sort(key=lambda s: (-abs(signals[s].mr_score), s))
    selected_entries = set(entry_candidates[:slots_left])
    for sym in entry_candidates[slots_left:]:
        raw_target_fracs[sym] = 0.0
        old_d = signals[sym]
        signals[sym] = SignalDecision(
            symbol=old_d.symbol,
            action="hold_flat",
            reason="max_concurrent_positions",
            target_frac=0.0,
            mr_score=old_d.mr_score,
            zf=old_d.zf,
            r1=old_d.r1,
            rf=old_d.rf,
            sh=old_d.sh,
            turn_intact=old_d.turn_intact,
            pnl_pct=old_d.pnl_pct,
            peak_ret=old_d.peak_ret,
            funding_hourly=old_d.funding_hourly,
        )

    # Account for held positions (long AND short) lacking a valid quote this cycle, plus residual clipped exits.
    unquoted_held_frac = 0.0
    for sym, pos in positions.items():
        if sym in valid_prices or not math.isfinite(pos.qty) or pos.qty == 0.0:
            continue
        hist_buf = runtime.history.get(sym)
        mark = hist_buf[-1] if hist_buf else (pos.entry_price or 0.0)
        if math.isfinite(mark) and mark > 0.0:
            unquoted_held_frac += (abs(pos.qty) * mark * UNIT_MULTIPLIER) / equity
    remaining_gross_cap = max(0.0, cfg.max_gross_exposure - unquoted_held_frac - residual_exiting_frac)
    capped_fracs = cap_gross_exposure(raw_target_fracs, cfg.max_asset_frac, remaining_gross_cap)

    planned_orders: list[dict[str, Any]] = []
    remaining_cash = max(0.0, cash_available * 0.98)
    min_delta_usd = max(cfg.min_trade_usd, equity * cfg.rebalance_band_frac)

    # Emit exits / reductions first to free cash/margin cleanly.
    ordered_symbols = sorted(
        valid_prices.keys(),
        key=lambda s: (0 if capped_fracs.get(s, 0.0) == 0.0 else 1, s),
    )
    for symbol in ordered_symbols:
        price = valid_prices[symbol]
        decision = signals[symbol]
        pos = positions.get(symbol, PositionInfo())
        if decision.action == "warmup" or decision.reason == "invalid_history":
            continue
        unit_value = price * UNIT_MULTIPLIER
        current_value = pos.qty * unit_value
        target_frac = capped_fracs.get(symbol, 0.0)
        if pos.qty > 0.0 and target_frac < 0.0:
            target_frac = 0.0
        elif pos.qty < 0.0 and target_frac > 0.0:
            target_frac = 0.0
        target_value = equity * target_frac
        delta_usd = target_value - current_value
        if delta_usd == 0.0:
            continue

        perp = is_perp_symbol(symbol)
        spec = get_instrument_spec(symbol, runtime.instrument_specs)
        inc = spec.qty_increment if spec else None
        min_q = spec.min_qty if spec else None

        is_closing_long = pos.qty > 0.0 and delta_usd < 0.0
        is_closing_short = pos.qty < 0.0 and delta_usd > 0.0
        if is_closing_long or is_closing_short:
            is_exit_target = target_frac == 0.0
            if not is_exit_target and abs(delta_usd) < min_delta_usd:
                continue
            raw_close_qty: float | str = (
                pos.abs_qty_text if is_exit_target else min(abs(pos.qty), abs(delta_usd) / unit_value)
            )
            if perp:
                close_qty = cap_qty_to_order_usd(raw_close_qty, unit_value, max_order_usd, inc, min_q)
                if is_exit_target and close_qty != "0":
                    close_qty = _step_down_for_tradeable_remainder(pos.abs_qty_text, close_qty, inc, min_q)
                position_effect: str | None = "close"
            else:
                capped_spot = min(float(raw_close_qty), max_order_usd / unit_value) if unit_value > 0.0 else 0.0
                close_qty = normalize_decimal_str(pos.abs_qty_text) if (is_exit_target and capped_spot >= abs(pos.qty)) else floor_qty(capped_spot)
                position_effect = None
            if close_qty == "0" or float(close_qty) <= 0.0:
                if is_exit_target and not dry_run:
                    _clear_flat_symbol_state(persisted, symbol, now_ts, cfg)
                continue

            # Determine whether this clip completely flattens the position (or leaves only dust).
            try:
                rem_qty = max(Decimal("0"), Decimal(pos.abs_qty_text) - Decimal(close_qty))
            except InvalidOperation:
                rem_qty = Decimal("0")
            if perp:
                leaves_dust = rem_qty == 0 or format_qty_for_instrument(rem_qty, inc, min_q) == "0"
            else:
                leaves_dust = rem_qty <= Decimal("0.00000001")
            is_full_exit = is_exit_target and leaves_dust

            side = "sell" if is_closing_long else "buy"
            est_usd = round(float(close_qty) * unit_value, 2)
            order_req: dict[str, Any] | None = None
            if dry_run:
                cid_preview = f"mf1.{cfg.commit8}.{max(persisted.last_seq, int(now_ts)) + len(planned_orders) + 1}"
                order_req = build_order_request(
                    symbol=symbol,
                    side=side,
                    client_order_id=cid_preview,
                    qty_text=close_qty,
                    allow_perps=cfg.allow_perps,
                    position_effect=position_effect,
                )
            planned_orders.append(
                {
                    "symbol": symbol,
                    "side": side,
                    "position_effect": position_effect,
                    "qty_text": close_qty,
                    "notional_usd": None,
                    "est_usd": est_usd,
                    "reason": decision.reason,
                    "is_full_exit": is_full_exit,
                    "is_stop_loss": decision.reason.startswith("stop_loss:"),
                    "price": price,
                    **({"order_preview": order_req} if order_req is not None else {}),
                }
            )
            if not perp and is_full_exit:
                remaining_cash += est_usd * 0.98
            continue

        # Opening or staging leg 2 of same-side exposure (never add when latched for exit).
        if symbol in persisted.pending_exits:
            continue
        is_opening_long = pos.qty >= 0.0 and delta_usd > 0.0
        is_opening_short = pos.qty <= 0.0 and delta_usd < 0.0
        if not (is_opening_long or is_opening_short):
            continue
        if is_opening_short and not (perp and cfg.allow_perps):
            continue
        if abs(delta_usd) < min_delta_usd:
            continue
        if pos.qty != 0.0:
            if (
                len(kept_held_symbols) > cfg.max_concurrent_positions
                or decision.reason == "min_hold_active"
                or decision.mr_score == 0.0
                or (is_opening_long and decision.mr_score <= 0.0)
                or (is_opening_short and decision.mr_score >= 0.0)
            ):
                continue
            last_add = persisted.last_add_at.get(symbol, 0.0)
            if last_add > 0.0 and (now_ts - last_add) < cfg.add_spacing_sec:
                continue

        desired_usd = abs(delta_usd)
        order_usd = floor_usd(min(desired_usd, max_order_usd, remaining_cash))
        if order_usd < min_delta_usd or order_usd <= 0.0:
            continue

        side = "buy" if is_opening_long else "sell"
        if perp:
            qty_str = cap_qty_to_order_usd(order_usd / unit_value, unit_value, max_order_usd, inc, min_q)
            if qty_str == "0" or float(qty_str) <= 0.0:
                continue
            est_usd = round(float(qty_str) * unit_value, 2)
            if est_usd < min_delta_usd or est_usd <= 0.0:
                continue
            notional_usd: float | None = None
            qty_text: str | None = qty_str
            position_effect = "open"
        else:
            qty_text = None
            notional_usd = round(order_usd, 2)
            est_usd = notional_usd
            position_effect = None

        order_req = None
        if dry_run:
            cid_preview = f"mf1.{cfg.commit8}.{max(persisted.last_seq, int(now_ts)) + len(planned_orders) + 1}"
            order_req = build_order_request(
                symbol=symbol,
                side=side,
                client_order_id=cid_preview,
                notional_usd=notional_usd,
                qty_text=qty_text,
                allow_perps=cfg.allow_perps,
                position_effect=position_effect,
            )
        planned_orders.append(
            {
                "symbol": symbol,
                "side": side,
                "position_effect": position_effect,
                "qty_text": qty_text,
                "notional_usd": notional_usd,
                "est_usd": est_usd,
                "reason": decision.reason,
                "is_full_exit": False,
                "is_stop_loss": False,
                "price": price,
                **({"order_preview": order_req} if order_req is not None else {}),
            }
        )
        remaining_cash = max(0.0, remaining_cash - est_usd)

    return {
        "drawdown_state": dd_state,
        "utc_day_state": utc_day_state,
        "pending_exits": dict(persisted.pending_exits),
        "max_concurrent_positions": cfg.max_concurrent_positions,
        "selected_new_entries": sorted(selected_entries),
        "fill_pacing": evaluate_fill_pacing(persisted.window_fills_seen, now_ts),
        "quote_checks": quote_checks,
        "signals": [
            {
                "symbol": d.symbol,
                "action": d.action,
                "reason": d.reason,
                "target_frac": round(capped_fracs.get(d.symbol, 0.0), 6),
                "mr_score": round(d.mr_score, 4),
                "zf": round(d.zf, 4) if d.zf is not None else None,
                "r1": round(d.r1, 6) if d.r1 is not None else None,
                "rf": round(d.rf, 6) if d.rf is not None else None,
                "sh": round(d.sh, 6) if d.sh is not None else None,
                "turn_intact": d.turn_intact,
                "pnl_pct": round(d.pnl_pct, 6) if d.pnl_pct is not None else None,
                "peak_ret": round(d.peak_ret, 6) if d.peak_ret is not None else None,
                "funding_hourly": round(d.funding_hourly, 8) if d.funding_hourly is not None else None,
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
    public_quote_fn: Callable[[Sequence[str], float | None], dict[str, MarketQuote]] = fetch_public_quotes,
    own_quote_fn: Callable[[BotConfig, str, float | None], MarketQuote | None] = fetch_own_quote,
    hl_candle_fn: Callable[..., list[float]] | None = None,
    kraken_candle_fn: Callable[..., list[float]] | None = None,
    window_open_equity_fn: Callable[[BotRuntime, str, float], float | None] | None = None,
) -> dict[str, Any]:
    t = time.time() if now_ts is None else now_ts
    cfg = runtime.cfg
    persisted = runtime.persisted

    if not runtime.specs_loaded:
        runtime.instrument_specs = fetch_instrument_specs(cfg.base_url, runtime.api_key, cfg.symbols, api_fn=api_fn)
        runtime.specs_loaded = True

    account = api_fn(cfg.base_url, runtime.api_key, "/v1/account", None)
    equity = float(account.get("equity") or 0.0)
    if not math.isfinite(equity) or equity <= 0.0:
        raise RuntimeError("Account equity unavailable or non-positive")
    cash_available = extract_cash_available(account, equity)

    today_utc = utc_date_str(t)
    if window_open_equity_fn is not None:
        window_open_eq = window_open_equity_fn(runtime, today_utc, t)
    else:
        window_open_eq = fetch_window_open_equity(runtime, today_utc, t, api_fn=api_fn)

    pos_list = api_fn(cfg.base_url, runtime.api_key, "/v1/positions", None)
    positions = parse_positions(pos_list, persisted.entry_prices)
    for sym in cfg.symbols:
        if positions.get(sym, PositionInfo()).qty == 0.0:
            _clear_flat_symbol_state(persisted, sym, t, cfg)

    seeded_count = 0
    if cfg.use_public_prices:
        seeded_count = seed_symbol_history(
            runtime,
            symbols=cfg.symbols,
            now_ts=t,
            hl_candle_fn=fetch_hyperliquid_candles if hl_candle_fn is None else hl_candle_fn,
            kraken_candle_fn=fetch_kraken_candles if kraken_candle_fn is None else kraken_candle_fn,
        )
        try:
            quotes = public_quote_fn(cfg.symbols, t)
        except Exception as exc:
            print(f"[{utc_now_iso(t)}] price source failed, cycle skipped: {exc}", file=sys.stderr)
            return {"status": "price_feed_error", "error": str(exc), "executed": [], "seeded_count": seeded_count}
    else:
        quotes = {}
        for sym in cfg.symbols:
            try:
                q = own_quote_fn(cfg, sym, t)
            except Exception as exc:
                print(f"[{utc_now_iso(t)}] {sym} quote failed: {exc}", file=sys.stderr)
                continue
            if q is not None:
                quotes[sym] = q

    plan = plan_cycle(
        runtime,
        equity,
        cash_available,
        positions,
        quotes,
        t,
        dry_run=False,
        window_open_equity=window_open_eq,
    )
    pacing = plan["fill_pacing"]
    if pacing["status"] == "behind_pace":
        print(
            f"[{utc_now_iso(t)}] pacing warning: window_fills={pacing['window_fills']}/{pacing['min_fills']} "
            f"(expected {pacing['expected_fills_at_pace']}, remaining {pacing['remaining_hours']}h)",
            file=sys.stderr,
        )

    executed: list[dict[str, Any]] = []
    refused = 0
    close_failed = False
    for item in plan["planned_orders"]:
        symbol = item["symbol"]
        side = item["side"]
        pos_eff = item.get("position_effect")
        is_close_order = pos_eff == "close" or (pos_eff is None and side == "sell")
        if close_failed and not is_close_order:
            print(f"[{utc_now_iso(t)}] {symbol} open skipped due to prior refused close this cycle", file=sys.stderr)
            continue
        # Monotonic wall-clock-floored tag persisted atomically BEFORE POST /v1/orders.
        cid = persisted.next_client_order_id(now_ts=t, state_file=cfg.state_file)
        order_request = build_order_request(
            symbol=symbol,
            side=side,
            client_order_id=cid,
            notional_usd=item["notional_usd"],
            qty_text=item["qty_text"],
            allow_perps=cfg.allow_perps,
            position_effect=pos_eff,
        )
        persisted.record_order_attempt(cid, state_file=cfg.state_file, now_ts=t)
        try:
            accepted = api_fn(cfg.base_url, runtime.api_key, "/v1/orders", order_request)
        except (RuntimeError, OSError) as exc:
            refused += 1
            if is_close_order:
                close_failed = True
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

        pos_eff = item.get("position_effect")
        is_open_or_add = pos_eff == "open" or (pos_eff is None and side == "buy")
        if is_open_or_add:
            prev_pos = positions.get(symbol, PositionInfo())
            fill_price = float(item["price"])
            add_qty = float(item["qty_text"]) if item["qty_text"] is not None else (
                float(item["notional_usd"] or 0.0) / fill_price if fill_price > 0.0 else 0.0
            )
            same_side = (side == "buy" and prev_pos.qty > 0.0) or (side == "sell" and prev_pos.qty < 0.0)
            if same_side and prev_pos.entry_price is not None and add_qty > 0.0:
                prev_abs = abs(prev_pos.qty)
                persisted.entry_prices[symbol] = (
                    prev_abs * prev_pos.entry_price + add_qty * fill_price
                ) / (prev_abs + add_qty)
            else:
                persisted.entry_prices[symbol] = fill_price
                persisted.peak_ret.pop(symbol, None)
                persisted.opened_ts[symbol] = t
            persisted.last_add_at[symbol] = t
        elif item["is_full_exit"]:
            exit_reason = persisted.pending_exits.get(symbol, item["reason"])
            cd = cooldown_for_exit_reason(exit_reason, cfg)
            persisted.pending_exits.pop(symbol, None)
            persisted.entry_prices.pop(symbol, None)
            persisted.peak_ret.pop(symbol, None)
            persisted.last_add_at.pop(symbol, None)
            persisted.opened_ts.pop(symbol, None)
            if cd > 0.0:
                persisted.cooldowns[symbol] = t + cd
        persisted.save(cfg.state_file, now_ts=t)
        size_desc = f"${order_request['notional']}" if "notional" in order_request else str(order_request["qty"])
        eff_desc = f" eff={order_request['position_effect']}" if "position_effect" in order_request else ""
        print(
            f"[{utc_now_iso(t)}] {side}{eff_desc} {size_desc} {symbol} id={cid} order={order_id} "
            f"status={order_status} reason={item['reason']}"
        )
        executed.append(
            {
                "symbol": symbol,
                "side": side,
                "position_effect": order_request.get("position_effect"),
                "client_order_id": cid,
                "order_id": order_id,
                "status": order_status,
            }
        )

    persisted.save(cfg.state_file, now_ts=t)
    active_pos = sum(1 for p in positions.values() if p.qty != 0.0)
    dd = plan["drawdown_state"]
    utc_st = plan["utc_day_state"]
    print(
        f"[{utc_now_iso(t)}] cycle eq=${equity:.2f} open_eq=${utc_st['open_equity_usd']:.2f} "
        f"day_ret={utc_st['day_return_pct'] * 100:+.2f}% gross={plan['gross_target_exposure']:.4f} "
        f"active={active_pos}/{cfg.max_concurrent_positions} pend={len(persisted.pending_exits)} "
        f"seeded={seeded_count} orders={len(executed)}/{len(executed) + refused} refused={refused} "
        f"dd={dd['drawdown_pct'] * 100:.2f}% utc_lock={utc_st['locked']} "
        f"utc_cd={utc_st['cooldown_active']} halt={dd['circuit_breaker_halted']}"
    )
    return {"status": "ok", "plan": plan, "executed": executed, "refused": refused, "seeded_count": seeded_count}


def _make_exhaustion_turn_series(
    p0: float,
    direction: str,
    step_4h: float = 0.012,
    bounce_1h: float = 0.004,
) -> list[float]:
    """Build 25 closed 1h bars ending with a 4h exhaustion + 1h reversal turn."""
    bars = [p0 * math.exp(0.0004 * math.sin(i * 1.1)) for i in range(21)]
    anchor = bars[-1]
    if direction == "long":
        # 3 sharp down bars followed by a 1h bounce bar -> zf <= -1.60, r1 > 0.
        bars.extend([anchor * (1.0 - step_4h), anchor * (1.0 - 2.0 * step_4h), anchor * (1.0 - 3.0 * step_4h)])
        bars.append(bars[-1] * (1.0 + bounce_1h))
    elif direction == "short":
        # 3 sharp up bars followed by a 1h fade bar -> zf >= +1.60, r1 < 0.
        bars.extend([anchor * (1.0 + step_4h), anchor * (1.0 + 2.0 * step_4h), anchor * (1.0 + 3.0 * step_4h)])
        bars.append(bars[-1] * (1.0 - bounce_1h))
    else:
        bars.extend([anchor * (1.0 + 0.0003 * math.cos(i)) for i in range(4)])
    return [round(p, 6) for p in bars]


def build_synthetic_dry_run_series(symbol: str) -> tuple[list[float], float]:
    """Deterministic offline 25 closed 1h bars + live_mid for verifying v4 --dry-run."""
    base = symbol_base(symbol)
    base_prices = {
        "BTC": 95000.0,
        "ETH": 3400.0,
        "HYPE": 32.0,
        "ZEC": 45.0,
        "SOL": 190.0,
        "NEAR": 5.5,
        "XRP": 2.4,
        "DOGE": 0.34,
        "ADA": 0.90,
        "UNI": 12.5,
    }
    p0 = base_prices.get(base, 100.0)
    if base == "BTC":
        bars = _make_exhaustion_turn_series(p0, "long", step_4h=0.015, bounce_1h=0.005)
        return bars, bars[-1] * 1.001
    if base == "ETH":
        bars = _make_exhaustion_turn_series(p0, "short", step_4h=0.011, bounce_1h=0.005)
        return bars, bars[-1] * 0.999
    if base == "ZEC":
        bars = _make_exhaustion_turn_series(p0, "long", step_4h=0.010, bounce_1h=0.005)
        return bars, bars[-1] * 1.001
    if base == "HYPE":
        # Valid long signal blocked by crowded positive funding in run_dry_run.
        bars = _make_exhaustion_turn_series(p0, "long", step_4h=0.012, bounce_1h=0.005)
        return bars, bars[-1] * 1.001
    if base == "SOL":
        # Closed 1h turned up, but live_mid slipped back below c[-2] -> turn_intact False!
        bars = _make_exhaustion_turn_series(p0, "long", step_4h=0.012, bounce_1h=0.004)
        return bars, bars[-2] * 0.998
    if base == "ADA":
        # Valid short signal -> tests MAX_POSITIONS=3 ranking cap.
        bars = _make_exhaustion_turn_series(p0, "short", step_4h=0.009, bounce_1h=0.004)
        return bars, bars[-1] * 0.999
    if base == "XRP":
        # Synthetic held legacy short facing an oversold bounce -> legacy_v3_cleanup 2-leg close!
        bars = _make_exhaustion_turn_series(p0, "long", step_4h=0.012, bounce_1h=0.005)
        return bars, bars[-1] * 1.001
    bars = _make_exhaustion_turn_series(p0, "flat")
    return bars, bars[-1]


def run_dry_run(
    cfg: BotConfig,
    rejected_symbols: list[str],
    equity: float = 10_000.0,
    window_fills: int = 0,
    live_quotes: bool = False,
    now_ts: float | None = None,
) -> dict[str, Any]:
    t = time.time() if now_ts is None else now_ts
    persisted = PersistedState(
        commit8=cfg.commit8,
        last_seq=int(t),
        peak_equity=equity,
        peak_equity_ts=t,
        window_fills_seen=window_fills,
    )
    runtime = BotRuntime(cfg=cfg, api_key="", persisted=persisted)

    quotes: dict[str, MarketQuote] = {}
    positions: dict[str, PositionInfo] = {}
    if live_quotes:
        seed_symbol_history(runtime, symbols=cfg.symbols, now_ts=t)
        quotes = fetch_public_quotes(cfg.symbols, now_ts=t)
    else:
        for sym in cfg.symbols:
            bars, live_mid = build_synthetic_dry_run_series(sym)
            runtime.history[sym] = deque(bars, maxlen=HISTORY_MAXLEN)
            runtime.candle_hour_bucket[sym] = int(t // cfg.bar_sec)
            half_spread = live_mid * 0.0001  # 2 bps total spread
            base = symbol_base(sym)
            funding = 0.0005 if base == "HYPE" else (0.00005 if is_perp_symbol(sym) else None)
            quotes[sym] = MarketQuote(
                symbol=sym,
                mid=live_mid,
                bid=live_mid - half_spread,
                ask=live_mid + half_spread,
                timestamp=t,
                volume_24h_usd=150_000_000.0,
                source="synthetic_offline",
                funding_hourly=funding,
            )
            # Legacy XRP short ~$3,600 (0.36x) triggers legacy_v3_cleanup 2-leg close (clip 1 <= $2,400).
            if sym == "XRP-PERP.HYPERLIQUID":
                xrp_qty = int(math.floor((0.36 * equity) / live_mid))
                positions[sym] = PositionInfo(qty=-float(xrp_qty), qty_text=f"-{xrp_qty}", entry_price=live_mid)

    plan = plan_cycle(
        runtime,
        equity=equity,
        cash_available=equity,
        positions=positions,
        quotes=quotes,
        now_ts=t,
        dry_run=True,
    )

    previews: list[dict[str, Any]] = []
    tagged_ok = 0
    for idx, item in enumerate(plan["planned_orders"], start=1):
        order_req = item.get("order_preview")
        if not isinstance(order_req, dict):
            cid = f"mf1.{cfg.commit8}.{max(persisted.last_seq, int(t)) + idx}"
            order_req = build_order_request(
                symbol=item["symbol"],
                side=item["side"],
                client_order_id=cid,
                notional_usd=item["notional_usd"],
                qty_text=item["qty_text"],
                allow_perps=cfg.allow_perps,
                position_effect=item.get("position_effect"),
            )
        cid = str(order_req.get("client_order_id", ""))
        if is_valid_order_tag(cid):
            tagged_ok += 1
        previews.append(
            {
                "reason": item["reason"],
                "est_usd": item["est_usd"],
                "is_full_exit": item["is_full_exit"],
                "order": order_req,
            }
        )

    perp_disabled_refused = not is_allowed_crypto_symbol("BTC-PERP.HYPERLIQUID", allow_perps=False)
    sample_daily = [0.0020, 0.0015, -0.0010, 0.0025, 0.0010, 0.0008, 0.0012, 0.0005]
    sample_eq = [equity]
    for r in sample_daily:
        sample_eq.append(sample_eq[-1] * (1.0 + r))
    tagged_share = (tagged_ok / len(previews)) if previews else 1.0

    return {
        "mode": "dry_run",
        "quote_mode": "live_readonly_public" if live_quotes else "synthetic_offline",
        "strategy_version": STRATEGY_VERSION,
        "strategy_name": STRATEGY_NAME,
        "competition": COMPETITION_SLUG,
        "asset_class": ASSET_CLASS,
        "commit8": cfg.commit8,
        "equity_usd": equity,
        "gamma": cfg.gamma,
        "bar_sec": cfg.bar_sec,
        "poll_sec": cfg.poll_sec,
        "max_asset_frac": cfg.max_asset_frac,
        "max_single_order_frac": cfg.max_single_order_frac,
        "max_gross_exposure": cfg.max_gross_exposure,
        "max_concurrent_positions": cfg.max_concurrent_positions,
        "min_hold_sec": cfg.min_hold_sec,
        "max_hold_sec": cfg.max_hold_sec,
        "mr_entry_z": cfg.mr_entry_z,
        "allow_perps": cfg.allow_perps,
        "allow_perps_false_refuses_perps": perp_disabled_refused,
        "symbols_configured": list(cfg.symbols),
        "symbols_rejected": rejected_symbols,
        "drawdown_state": plan["drawdown_state"],
        "utc_day_state": plan["utc_day_state"],
        "pending_exits": plan["pending_exits"],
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
    parser.add_argument("--live-quotes", action="store_true", help="With --dry-run, perform read-only Hyperliquid/Kraken quote fetch")
    parser.add_argument("--once", action="store_true", help="Run a single live strategy cycle and exit")
    parser.add_argument("--symbols", type=str, default="", help="Comma-separated crypto symbols override")
    parser.add_argument("--equity", type=float, default=10_000.0, help="Equity USD assumption for --dry-run")
    parser.add_argument("--window-fills", type=int, default=0, help="Known window_fills count for --dry-run pacing check")
    parser.add_argument("--state-file", type=str, default="", help="Path for persisted monotonic order counter & risk state")
    parser.add_argument("--reset-circuit-breaker", action="store_true", help="Explicitly clear a persisted circuit breaker halt")
    return parser.parse_args(argv)


def load_config(args: argparse.Namespace) -> tuple[BotConfig, list[str]]:
    base_url = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip() or DEFAULT_BASE_URL
    allow_perps = parse_bool_env("ALLOW_PERPS", default=True)
    raw_symbols = args.symbols.strip() or os.environ.get("TRADE_SYMBOLS", ",".join(DEFAULT_SYMBOLS))
    requested = [s.strip() for s in raw_symbols.split(",") if s.strip()]
    accepted, rejected = filter_crypto_universe(requested, allow_perps=allow_perps)
    if not accepted:
        raise CryptoGuardError(f"No allowed crypto symbols remain after allowlist filtering (rejected={rejected})")

    if args.dry_run:
        commit8_raw = os.environ.get("RACE_COMMIT8", "").strip() or "00000000"
    else:
        commit8_raw = required_env("RACE_COMMIT8")

    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "30")))
    max_asset_frac = float(os.environ.get("MAX_POSITION_FRAC", str(TARGET_ASSET_FRAC)))
    max_gross_exposure = float(os.environ.get("MAX_GROSS_EXPOSURE", str(MAX_GROSS_FRAC)))
    max_concurrent_positions = max(1, int(os.environ.get("MAX_CONCURRENT_POSITIONS", str(MAX_POSITIONS))))
    min_hold_sec = max(0.0, float(os.environ.get("MIN_HOLD_SEC", str(int(MIN_HOLD_SEC)))))
    max_hold_sec = max(min_hold_sec, float(os.environ.get("MAX_HOLD_SEC", str(int(MAX_HOLD_SEC)))))
    agent_handle = load_agent_handle()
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
        max_concurrent_positions=max_concurrent_positions,
        min_hold_sec=min_hold_sec,
        max_hold_sec=max_hold_sec,
        allow_perps=allow_perps,
        agent_handle=agent_handle,
        price_feed_url=price_feed_url,
        reference_prices=reference_prices,
        reference_price=reference_price,
        use_public_prices=use_public_prices,
        state_file=state_file,
    )
    return cfg, rejected


def main(argv: Sequence[str] | None = None) -> int:
    install_signal_handlers()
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
        f"Starting {COMPETITION_SLUG} bot {STRATEGY_VERSION} ({STRATEGY_NAME}, "
        f"asset_class={ASSET_CLASS}, tif={TIME_IN_FORCE}, symbols={','.join(cfg.symbols)}, "
        f"commit8={cfg.commit8}, poll_sec={cfg.poll_sec}, bar_sec={cfg.bar_sec}, "
        f"max_asset_frac={cfg.max_asset_frac}, max_single_order_frac={cfg.max_single_order_frac}, "
        f"max_gross_exposure={cfg.max_gross_exposure}, max_concurrent={cfg.max_concurrent_positions}, "
        f"min_hold_sec={cfg.min_hold_sec}, max_hold_sec={cfg.max_hold_sec}, "
        f"allow_perps={cfg.allow_perps}, handle={cfg.agent_handle or 'auto'})"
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
