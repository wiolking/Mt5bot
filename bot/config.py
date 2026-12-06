"""
All configuration comes from environment variables (Railway "Variables" tab).
See README.md / .env.example for the full list. Every strategy setting defaults to the
indicator's own default so an untouched variable behaves like the TradingView script.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import List, Optional

from .indicator import IndicatorParams, SL_ATR, SL_SUPERTREND, SL_WICK, warmup_bars


class ConfigError(Exception):
    pass


TIMEFRAMES = ["M1", "M2", "M3", "M4", "M5", "M6", "M10", "M12", "M15", "M20", "M30",
              "H1", "H2", "H3", "H4", "H6", "H8", "H12", "D1", "W1", "MN1"]
DWM_TIMEFRAMES = {"D1", "W1", "MN1"}

SIGNAL_PRESETS = {  # smoothing length, band factor
    "conservative": (30, 4.0),
    "default": (20, 3.0),
    "aggressive": (14, 2.5),
    "scalping": (10, 2.0),
}
RISK_PRESETS = {  # SL multiplier (x ATR), TP1, TP2, TP3 (x risk)
    "conservative": (2.5, 1.0, 2.0, 4.0),
    "balanced": (1.5, 1.0, 2.0, 3.0),
    "aggressive": (1.0, 1.5, 2.5, 4.0),
    "scalping": (0.8, 0.8, 1.5, 2.0),
}
SL_MODES = {
    "supertrend": SL_SUPERTREND,
    "wick-anchored": SL_WICK,
    "wick": SL_WICK,
    "atr": SL_ATR,
}
SESSION_PRESETS = {
    "london + new york": "lny", "london+new york": "lny", "lny": "lny",
    "london": "london", "new york": "ny", "newyork": "ny", "ny": "ny",
    "asia": "asia", "custom": "custom",
}


@dataclass
class PairSpec:
    symbol: str
    timeframe: str
    lot: float


@dataclass
class Config:
    # MT5
    mt5_login: int
    mt5_password: str
    mt5_server: str
    mt5_server_address: str
    mt5_server_port: int
    mt5_path: Optional[str]
    terminal_start_wait: int
    init_timeout_ms: int
    # Telegram
    tg_token: str
    tg_chat_id: str
    tg_group_id: str
    # Trading
    pairs: List[PairSpec]
    max_open_trades: int
    max_trades_per_pair: int
    magic: int
    deviation: int
    history_bars: int
    poll_seconds: float
    heartbeat_hours: float
    log_level: str
    # Strategy
    preset_name: str
    risk_preset_name: str
    params: IndicatorParams
    break_even: bool
    trail_stop: bool
    # Session filter
    session_filter: bool
    session_name: str
    session_custom_window: str
    session_custom_tz: str
    skip_weekends: bool
    server_utc_offset_hours: Optional[float]


def _raw(name: str) -> Optional[str]:
    v = os.environ.get(name)
    if v is None:
        return None
    v = v.strip()
    return v if v != "" else None


def _str(name: str, default: str) -> str:
    v = _raw(name)
    return default if v is None else v


def _bool(name: str, default: bool) -> bool:
    v = _raw(name)
    if v is None:
        return default
    s = v.lower()
    if s in ("1", "true", "yes", "y", "on"):
        return True
    if s in ("0", "false", "no", "n", "off"):
        return False
    raise ConfigError(f"{name} must be true or false (got '{v}')")


def _int(name: str, default: int, lo: Optional[int] = None, hi: Optional[int] = None) -> int:
    v = _raw(name)
    if v is None:
        x = default
    else:
        try:
            x = int(float(v))
        except ValueError:
            raise ConfigError(f"{name} must be a whole number (got '{v}')")
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ConfigError(f"{name} must be between {lo} and {hi} (got {x})")
    return x


def _float(name: str, default: float, lo: Optional[float] = None, hi: Optional[float] = None) -> float:
    v = _raw(name)
    if v is None:
        x = default
    else:
        try:
            x = float(v)
        except ValueError:
            raise ConfigError(f"{name} must be a number (got '{v}')")
    if (lo is not None and x < lo) or (hi is not None and x > hi):
        raise ConfigError(f"{name} must be between {lo} and {hi} (got {x})")
    return x


def parse_pairs(text: str, default_tf: str, default_lot: float) -> List[PairSpec]:
    """PAIRS format: SYMBOL[:TIMEFRAME[:LOT]] separated by commas, e.g. EURUSD,GBPUSD:H1,XAUUSD:M30:0.02"""
    pairs: List[PairSpec] = []
    seen = set()
    for item in text.replace(";", ",").replace("\n", ",").split(","):
        item = item.strip()
        if not item:
            continue
        parts = [x.strip() for x in item.split(":")]
        if len(parts) > 3:
            raise ConfigError(f"PAIRS entry '{item}' has too many parts. Use SYMBOL[:TIMEFRAME[:LOT]]")
        symbol = parts[0]
        if not symbol:
            raise ConfigError(f"PAIRS entry '{item}' has no symbol")
        tf = parts[1].upper() if len(parts) > 1 and parts[1] else default_tf
        if tf not in TIMEFRAMES:
            raise ConfigError(f"Unknown timeframe '{tf}' for {symbol}. Use one of: {', '.join(TIMEFRAMES)}")
        lot = default_lot
        if len(parts) > 2 and parts[2]:
            try:
                lot = float(parts[2])
            except ValueError:
                raise ConfigError(f"Lot '{parts[2]}' for {symbol} is not a number")
        if lot <= 0:
            raise ConfigError(f"Lot for {symbol} must be greater than 0")
        if symbol in seen:
            raise ConfigError(f"Symbol {symbol} is listed twice in PAIRS")
        seen.add(symbol)
        pairs.append(PairSpec(symbol, tf, lot))
    if not pairs:
        raise ConfigError("PAIRS is empty. Example: PAIRS=EURUSD,GBPUSD,XAUUSD")
    return pairs


def load_config() -> Config:
    # ── MT5 account ─────────────────────────────────────────────────────────────────────
    login_raw = _raw("MT5_LOGIN")
    if login_raw is None:
        raise ConfigError("MT5_LOGIN is missing")
    try:
        login = int(login_raw)
    except ValueError:
        raise ConfigError("MT5_LOGIN must be the numeric account number")
    password = _raw("MT5_PASSWORD")
    if password is None:
        raise ConfigError("MT5_PASSWORD is missing")
    # (the password is read as typed; only surrounding spaces are removed by _raw)

    # ── Telegram ────────────────────────────────────────────────────────────────────────
    token = _raw("TELEGRAM_BOT_TOKEN")
    if token is None:
        raise ConfigError("TELEGRAM_BOT_TOKEN is missing")
    chat_id = _str("TELEGRAM_CHAT_ID", "")
    group_id = _str("TELEGRAM_GROUP_ID", "")
    if not chat_id and not group_id:
        raise ConfigError("Set TELEGRAM_CHAT_ID (private alerts) and/or TELEGRAM_GROUP_ID (group order alerts)")

    # ── Pairs / timeframes / lots ───────────────────────────────────────────────────────
    default_tf = _str("TIMEFRAME", "M15").upper()
    if default_tf not in TIMEFRAMES:
        raise ConfigError(f"TIMEFRAME '{default_tf}' is not valid. Use one of: {', '.join(TIMEFRAMES)}")
    default_lot = _float("LOT_SIZE", 0.01, lo=0.0001)
    pairs = parse_pairs(_str("PAIRS", ""), default_tf, default_lot)

    # ── Strategy: Signal Preset ─────────────────────────────────────────────────────────
    preset_name = _str("SIGNAL_PRESET", "Default")
    pkey = preset_name.lower()
    if pkey == "custom":
        smooth_len = _int("SMOOTH_LENGTH", 21, 2, 200)
        band_factor = _float("BAND_FACTOR", 2.0, 0.5, 10.0)
    elif pkey in SIGNAL_PRESETS:
        smooth_len, band_factor = SIGNAL_PRESETS[pkey]
    else:
        raise ConfigError("SIGNAL_PRESET must be Conservative, Default, Aggressive, Scalping or Custom")

    # ── Strategy: Risk preset ───────────────────────────────────────────────────────────
    risk_name = _str("RISK_PRESET", "Balanced")
    rkey = risk_name.lower()
    if rkey == "custom":
        sl_mult = _float("SL_MULTIPLIER", 1.5, 0.5, 5.0)
        tp1 = _float("TP1_MULT", 1.0, 0.5, 5.0)
        tp2 = _float("TP2_MULT", 2.0, 1.0, 10.0)
        tp3 = _float("TP3_MULT", 3.0, 1.5, 15.0)
    elif rkey in RISK_PRESETS:
        sl_mult, tp1, tp2, tp3 = RISK_PRESETS[rkey]
    else:
        raise ConfigError("RISK_PRESET must be Conservative, Balanced, Aggressive, Scalping or Custom")
    if not (tp1 < tp2 < tp3):
        raise ConfigError("Invalid TP multipliers: required TP1 < TP2 < TP3")

    sl_key = _str("SL_MODE", "ATR").lower()
    if sl_key not in SL_MODES:
        raise ConfigError("SL_MODE must be SuperTrend, Wick-Anchored or ATR")

    vol_len = _int("VOLATILITY_WINDOW", 20, 5, 200)
    base_len = _int("BASELINE_VOLATILITY_WINDOW", 100, 20, 1000)
    if base_len <= vol_len:
        raise ConfigError("BASELINE_VOLATILITY_WINDOW must be longer than VOLATILITY_WINDOW")

    params = IndicatorParams(
        smooth_len=smooth_len,
        band_factor=band_factor,
        spike_proof=_bool("SPIKE_PROOF_FLIPS", True),
        block_chop=_bool("BLOCK_CHOP", True),
        chop_vr=_float("CHOP_THRESHOLD", 0.8, 0.4, 1.0),
        block_expansion=_bool("BLOCK_EXPANSION", True),
        vol_high=_float("EXPANSION_THRESHOLD", 1.3, 1.05, 5.0),
        vol_low=_float("COMPRESSION_THRESHOLD", 0.8, 0.1, 0.95),
        counter_slope=_float("COUNTER_SLOPE_LIMIT", 0.0, 0.0, 5.0),
        min_score=_int("MIN_SCORE", 0, 0, 100),
        sl_mode=SL_MODES[sl_key],
        sl_mult=sl_mult,
        tp1_mult=tp1,
        tp2_mult=tp2,
        tp3_mult=tp3,
        atr_len=_int("ATR_LENGTH", 13, 5, 50),
        vol_len=vol_len,
        base_len=base_len,
        outlier_sigma=_float("SPIKE_THRESHOLD", 4.0, 2.5, 10.0),
        regime_len=_int("REGIME_WINDOW", 100, 30, 500),
        shift_run=_int("LEVEL_SHIFT_CONFIRMATION", 3, 1, 10),
    )

    # ── Session filter ──────────────────────────────────────────────────────────────────
    sess_name = _str("SESSION", "London + New York").lower()
    if sess_name not in SESSION_PRESETS:
        raise ConfigError("SESSION must be 'London + New York', London, 'New York', Asia or Custom")
    offset_raw = _raw("SERVER_UTC_OFFSET_HOURS")
    offset = None
    if offset_raw is not None:
        try:
            offset = float(offset_raw)
        except ValueError:
            raise ConfigError("SERVER_UTC_OFFSET_HOURS must be a number such as 2 or 3")

    history = _int("HISTORY_BARS", 3000, 300, 50000)
    if history < warmup_bars(params) + 50:
        raise ConfigError(f"HISTORY_BARS must be at least {warmup_bars(params) + 50} for these settings")

    return Config(
        mt5_login=login,
        mt5_password=password,
        mt5_server=_str("MT5_SERVER", "Headway-Demo"),
        mt5_server_address=_str("MT5_SERVER_ADDRESS", "mt5.demo.trade-hw.online"),
        mt5_server_port=_int("MT5_SERVER_PORT", 443, 1, 65535),
        mt5_path=_raw("MT5_PATH") or _raw("MT5_TERMINAL_PATH"),
        terminal_start_wait=_int("TERMINAL_START_WAIT_SECONDS", 20, 0, 300),
        init_timeout_ms=_int("MT5_INIT_TIMEOUT_SECONDS", 120, 10, 600) * 1000,
        tg_token=token,
        tg_chat_id=chat_id,
        tg_group_id=group_id,
        pairs=pairs,
        max_open_trades=_int("MAX_OPEN_TRADES", 5, 0, 1000),
        max_trades_per_pair=_int("MAX_TRADES_PER_PAIR", 1, 1, 100),
        magic=_int("MAGIC_NUMBER", 740011, 1, 2147483647),
        deviation=_int("DEVIATION_POINTS", 30, 0, 10000),
        history_bars=history,
        poll_seconds=_float("POLL_SECONDS", 5.0, 1.0, 120.0),
        heartbeat_hours=_float("HEARTBEAT_HOURS", 6.0, 0.0, 168.0),
        log_level=_str("LOG_LEVEL", "INFO").upper(),
        preset_name=preset_name,
        risk_preset_name=risk_name,
        params=params,
        break_even=_bool("BREAK_EVEN", True),
        trail_stop=_bool("TRAIL_STOP", False),
        session_filter=_bool("SESSION_FILTER", False),
        session_name=SESSION_PRESETS[sess_name],
        session_custom_window=_str("SESSION_CUSTOM_WINDOW", "0900-1700"),
        session_custom_tz=_str("SESSION_CUSTOM_TZ", "Exchange"),
        skip_weekends=_bool("SKIP_WEEKENDS", False),
        server_utc_offset_hours=offset,
    )
