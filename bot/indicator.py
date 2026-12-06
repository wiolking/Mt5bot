"""
Python port of "Kalman SuperTrend Sentinel [WillyAlgoTrader]" v5.3.2 (TradingView, Pine v6).

Only the parts that drive trading are ported: Kalman filter, SuperTrend flips, volatility
regime, chop (variance ratio) regime, score, ATR and the SL / TP distance logic.
Purely visual or informational parts (dashboard, forecast cone, pullback marks, edge marks,
alerts text) are intentionally left out because the strategy never trades them.

The code works bar by bar exactly like Pine does: every bar is processed in order and the
`var` variables of Pine are carried from bar to bar. `None` plays the role of Pine's `na`.

Source is always `close`. All bars passed in must be CLOSED bars.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import median
from typing import List, Optional, Sequence

# ── Constants (same names and values as the Pine script) ─────────────────────────────────
MIN_WARMUP_BARS = 50
SEED_BARS = 10
CHI2_MEDIAN = 0.455
SLOPE_RESET_SHARE = 0.25
SHIFT_RETRACE = 0.5
VOL_HYST = 0.5
WICK_BUFFER_ATR = 0.25
WICK_MIN_ATR = 0.5

SCORE_EFF_MAX = 40.0
SCORE_VOL_MAX = 30.0
SCORE_VOL_NORMAL = 20.0
SCORE_VOL_EXP = 5.0
SCORE_THRUST_MAX = 30.0
ER_FULL = 0.6
THRUST_FULL = 1.5
TREND_VR_ENTER = 1.2
TREND_VR_EXIT = 1.1
CHOP_VR_EXIT_GAP = 0.1

SL_ATR = "ATR"
SL_WICK = "Wick-Anchored"
SL_SUPERTREND = "SuperTrend"


@dataclass
class IndicatorParams:
    # Main (effective values after the Signal Preset is resolved)
    smooth_len: int = 20
    band_factor: float = 3.0
    spike_proof: bool = True
    # Filters
    block_chop: bool = True
    chop_vr: float = 0.8
    block_expansion: bool = True
    vol_high: float = 1.3
    vol_low: float = 0.8
    counter_slope: float = 0.0
    min_score: int = 0
    # Risk (effective values after the Risk Preset is resolved)
    sl_mode: str = SL_ATR
    sl_mult: float = 1.5
    tp1_mult: float = 1.0
    tp2_mult: float = 2.0
    tp3_mult: float = 3.0
    atr_len: int = 13
    # Advanced
    vol_len: int = 20
    base_len: int = 100
    outlier_sigma: float = 4.0
    regime_len: int = 100
    shift_run: int = 3
    # Symbol
    min_tick: float = 0.00001  # syminfo.mintick (MT5: symbol point)


@dataclass
class BarState:
    """Everything the trading logic needs to know about one closed bar."""
    index: int
    warmed_up: bool
    close: float
    high: float
    low: float
    trend_dir: int            # SuperTrend direction: 1 bull, -1 bear, 0 not started
    prev_trend_dir: int       # trendDir[1]
    bull_flip: bool
    bear_flip: bool
    vol_regime: int           # 1 expansion, -1 compression, 0 normal
    market_regime: int        # 1 trend, -1 chop, 0 mixed
    signal_score: int
    trend_score: float
    risk_atr: float
    st_lower: Optional[float]
    st_upper: Optional[float]
    st_trail: Optional[float]
    kalman_level: Optional[float]
    vol_ratio: float
    var_ratio: float
    is_spike: bool


def _safe_div(num: Optional[float], den: Optional[float], fallback: float = 0.0) -> float:
    if num is None or den is None or den == 0:
        return fallback
    return num / den


def warmup_bars(p: IndicatorParams) -> int:
    return max(MIN_WARMUP_BARS, max(p.smooth_len, p.vol_len) * 2, p.base_len + SEED_BARS)


def pine_round(x: float) -> int:
    """Pine's math.round: nearest integer, halves round up."""
    return int(math.floor(x + 0.5))


def compute(highs: Sequence[float], lows: Sequence[float], closes: Sequence[float],
            p: IndicatorParams) -> List[BarState]:
    n = len(closes)
    if not (len(highs) == len(lows) == n):
        raise ValueError("highs, lows and closes must have the same length")

    # ── ATR(atr_len) = RMA of true range (ta.atr) ───────────────────────────────────────
    tr = [0.0] * n
    for i in range(n):
        if i == 0:
            tr[i] = highs[i] - lows[i]
        else:
            pc = closes[i - 1]
            tr[i] = max(highs[i] - lows[i], abs(highs[i] - pc), abs(lows[i] - pc))
    atr: List[Optional[float]] = [None] * n
    for i in range(n):
        if i == p.atr_len - 1:
            atr[i] = sum(tr[: p.atr_len]) / p.atr_len
        elif i >= p.atr_len:
            atr[i] = (tr[i] + (p.atr_len - 1) * atr[i - 1]) / p.atr_len  # type: ignore[operator]

    warm = warmup_bars(p)
    min_var = p.min_tick * p.min_tick
    smooth_alpha = 2.0 / (p.smooth_len + 1)
    process_ratio = (smooth_alpha ** 4) / 4.0
    fast_alpha = 2.0 / (p.vol_len + 1)
    base_alpha = 2.0 / (p.base_len + 1)
    clip_sq = p.outlier_sigma * p.outlier_sigma
    vol_high_exit = 1 + (p.vol_high - 1) * VOL_HYST
    vol_low_exit = 1 - (1 - p.vol_low) * VOL_HYST
    vr_lag = max(2, int(p.smooth_len / 2))
    vr_alpha = 2.0 / (p.regime_len + 1)
    chop_exit = p.chop_vr + CHOP_VR_EXIT_GAP

    # ── var state ───────────────────────────────────────────────────────────────────────
    seed_sq: List[float] = []
    bar_var_fast: Optional[float] = None
    bar_var_base: Optional[float] = None

    k_level: Optional[float] = None
    k_slope = 0.0
    k_p00: Optional[float] = None
    k_p01 = 0.0
    k_p11: Optional[float] = None
    shift_side = 0
    shift_ref: Optional[float] = None
    shift_jump: Optional[float] = None
    shift_age = 0

    st_lower: Optional[float] = None
    st_upper: Optional[float] = None
    st_dir = 0

    vol_regime = 0
    market_regime = 0
    vr_one_bar: Optional[float] = None
    vr_lag_bar: Optional[float] = None

    abs_change: List[float] = [0.0] * n  # abs(nz(source - source[1]))
    for i in range(1, n):
        abs_change[i] = abs(closes[i] - closes[i - 1])

    out: List[BarState] = []
    prev_trend_dir = 0

    for i in range(n):
        s = closes[i]
        is_warm = i >= warm
        bar_change: Optional[float] = None if i == 0 else s - closes[i - 1]

        # ── Bar volatility: robust EMAs of one-bar changes ──────────────────────────────
        bar_z = 0.0
        is_spike = False
        if bar_change is not None:
            if bar_var_fast is None:
                seed_sq.append(bar_change * bar_change)
                if len(seed_sq) >= SEED_BARS:
                    seed_var = max(median(seed_sq) / CHI2_MEDIAN, min_var)
                    bar_var_fast = seed_var
                    bar_var_base = seed_var
            else:
                bar_z = bar_change / math.sqrt(bar_var_fast)
                is_spike = abs(bar_z) > p.outlier_sigma
                clipped_sq = min(bar_change * bar_change, clip_sq * bar_var_fast)
                bar_var_fast = max((1 - fast_alpha) * bar_var_fast + fast_alpha * clipped_sq, min_var)
                bar_var_base = max((1 - base_alpha) * bar_var_base + base_alpha * clipped_sq, min_var)  # type: ignore[operator]

        # ── Kalman filter: state = [level, slope] ───────────────────────────────────────
        innovation: Optional[float] = None
        obs_weight = 1.0
        if k_level is None or bar_var_fast is None:
            k_level = s  # Pine: kLevel := sourceInput until the volatility seed exists
        else:
            meas_var = bar_var_fast
            if k_p00 is None:
                k_p00 = meas_var
                k_p11 = meas_var
            proc_var = meas_var * process_ratio
            pred_level = k_level + k_slope
            pred_p00 = k_p00 + 2 * k_p01 + k_p11 + proc_var / 3  # type: ignore[operator]
            pred_p01 = k_p01 + k_p11 + proc_var / 2  # type: ignore[operator]
            pred_p11 = k_p11 + proc_var  # type: ignore[operator]

            innovation = s - pred_level
            bar_side = 1 if (bar_change is not None and bar_change > 0) else -1
            is_reversion = (is_spike and shift_side != 0 and bar_side != shift_side
                            and abs(s - shift_ref) < SHIFT_RETRACE * abs(shift_jump))  # type: ignore[operator]
            if is_reversion:
                shift_side = 0
            elif is_spike:
                if shift_side != bar_side:
                    shift_side = bar_side
                    shift_ref = s - bar_change  # type: ignore[operator]
                shift_jump = s - shift_ref  # type: ignore[operator]
                shift_age = 0
                obs_weight = p.outlier_sigma / abs(bar_z)
            elif shift_side != 0:
                shift_age += 1
                if _safe_div(s - shift_ref, shift_jump) < SHIFT_RETRACE:  # type: ignore[operator]
                    shift_side = 0
                elif shift_age >= p.shift_run:
                    pred_p00 += innovation * innovation
                    pred_p11 += SLOPE_RESET_SHARE * innovation * innovation
                    shift_side = 0

            innov_var = pred_p00 + meas_var / obs_weight
            gain_level = pred_p00 / innov_var
            gain_slope = pred_p01 / innov_var
            k_level = pred_level + gain_level * innovation
            k_slope = k_slope + gain_slope * innovation
            k_p11 = pred_p11 - gain_slope * pred_p01
            k_p01 = (1 - gain_level) * pred_p01
            k_p00 = (1 - gain_level) * pred_p00

        bar_sigma = math.sqrt(bar_var_fast if bar_var_fast is not None else min_var)
        trend_score = _safe_div(k_slope * math.sqrt(p.smooth_len), bar_sigma)
        vol_ratio = math.sqrt(_safe_div(bar_var_fast, bar_var_base, 1.0))

        # ── SuperTrend: ratcheting bands around the Kalman baseline ─────────────────────
        raw_lower = k_level - p.band_factor * bar_sigma
        raw_upper = k_level + p.band_factor * bar_sigma
        is_flip_held = p.spike_proof and is_spike
        if is_warm and k_level is not None and bar_var_fast is not None:
            prev_dir = st_dir
            st_lower = raw_lower if (st_lower is None or prev_dir != 1 or raw_lower > st_lower) else st_lower
            st_upper = raw_upper if (st_upper is None or prev_dir != -1 or raw_upper < st_upper) else st_upper
            if st_dir == 0:
                st_dir = 1 if s >= k_level else -1
            elif st_dir == 1 and s < st_lower and not is_flip_held:
                st_dir = -1
            elif st_dir == -1 and s > st_upper and not is_flip_held:
                st_dir = 1
        trend_dir = st_dir
        st_trail = st_lower if trend_dir == 1 else st_upper if trend_dir == -1 else None

        # ── Volatility regime (hysteresis) ──────────────────────────────────────────────
        if is_warm:
            if vol_ratio > p.vol_high:
                vol_regime = 1
            elif vol_ratio < p.vol_low:
                vol_regime = -1
            elif vol_regime == 1 and vol_ratio < vol_high_exit:
                vol_regime = 0
            elif vol_regime == -1 and vol_ratio > vol_low_exit:
                vol_regime = 0

        # ── Market regime: variance ratio ───────────────────────────────────────────────
        lag_change: Optional[float] = s - closes[i - vr_lag] if i >= vr_lag else None
        if bar_change is not None and lag_change is not None:
            one_sq = bar_change * bar_change
            lag_sq = lag_change * lag_change / vr_lag
            vr_one_bar = one_sq if vr_one_bar is None else (1 - vr_alpha) * vr_one_bar + vr_alpha * one_sq
            vr_lag_bar = lag_sq if vr_lag_bar is None else (1 - vr_alpha) * vr_lag_bar + vr_alpha * lag_sq
        var_ratio = _safe_div(vr_lag_bar, vr_one_bar, 1.0)
        if is_warm:
            if var_ratio > TREND_VR_ENTER:
                market_regime = 1
            elif var_ratio < p.chop_vr:
                market_regime = -1
            elif market_regime == 1 and var_ratio < TREND_VR_EXIT:
                market_regime = 0
            elif market_regime == -1 and var_ratio > chop_exit:
                market_regime = 0

        # ── Score: efficiency + volatility + thrust ─────────────────────────────────────
        if i >= p.smooth_len - 1:
            path_len: Optional[float] = sum(abs_change[i - p.smooth_len + 1: i + 1])
        else:
            path_len = None
        s_lag = closes[i - p.smooth_len] if i >= p.smooth_len else s
        efficiency = _safe_div(abs(s - s_lag), path_len)
        score_side = trend_dir if trend_dir != 0 else (1 if trend_score >= 0 else -1)
        cross_band = st_upper if trend_dir == 1 else st_lower
        thrust = _safe_div(score_side * (s - cross_band) if cross_band is not None else None, bar_sigma)
        eff_pts = min(1.0, efficiency / ER_FULL) * SCORE_EFF_MAX
        vol_pts = SCORE_VOL_MAX if vol_regime == -1 else SCORE_VOL_EXP if vol_regime == 1 else SCORE_VOL_NORMAL
        thrust_pts = min(1.0, max(0.0, thrust) / THRUST_FULL) * SCORE_THRUST_MAX
        signal_score = pine_round(eff_pts + vol_pts + thrust_pts)

        bull_flip = trend_dir == 1 and prev_trend_dir == -1 and i > 0
        bear_flip = trend_dir == -1 and prev_trend_dir == 1 and i > 0

        out.append(BarState(
            index=i, warmed_up=is_warm, close=s, high=highs[i], low=lows[i],
            trend_dir=trend_dir, prev_trend_dir=prev_trend_dir,
            bull_flip=bull_flip, bear_flip=bear_flip,
            vol_regime=vol_regime, market_regime=market_regime,
            signal_score=signal_score, trend_score=trend_score,
            risk_atr=atr[i] if atr[i] is not None else 0.0,
            st_lower=st_lower, st_upper=st_upper, st_trail=st_trail,
            kalman_level=k_level, vol_ratio=vol_ratio, var_ratio=var_ratio, is_spike=is_spike,
        ))
        prev_trend_dir = trend_dir

    return out


# ── Signal logic (section 8 of the Pine script) ──────────────────────────────────────────

@dataclass
class SignalDecision:
    direction: int                 # 1 long, -1 short, 0 none
    flip: int                      # 1 bull flip, -1 bear flip, 0 no flip on this bar
    is_reversal: bool              # opposite position is open: close it, then open the new one
    blocked_reasons: List[str]     # why a flip did not become a signal (empty if it did)


def block_reasons(p: IndicatorParams, st: BarState, direction: int, session_ok: bool) -> List[str]:
    reasons: List[str] = []
    if p.block_expansion and st.vol_regime == 1:
        reasons.append("volatility expansion")
    if p.block_chop and st.market_regime == -1:
        reasons.append("chop regime")
    if st.signal_score < p.min_score:
        reasons.append(f"score {st.signal_score} below minimum {p.min_score}")
    if not session_ok:
        reasons.append("outside the allowed session / weekend")
    if p.counter_slope != 0:
        if direction == 1 and not st.trend_score >= -p.counter_slope:
            reasons.append("counter-slope")
        if direction == -1 and not st.trend_score <= p.counter_slope:
            reasons.append("counter-slope")
    return reasons


def decide_signal(p: IndicatorParams, st: BarState, active_dir: int, session_ok: bool) -> SignalDecision:
    """
    Port of confirmedLongSignal / confirmedShortSignal.
    `active_dir` is the direction of the position currently open for this symbol (0 = flat).
    Filters only gate entries from flat. A reversal of an open trade always passes.
    """
    flip = 1 if st.bull_flip else -1 if st.bear_flip else 0
    if flip == 0 or not st.warmed_up:
        return SignalDecision(0, 0, False, [])

    is_reversal = active_dir == -flip
    reasons = block_reasons(p, st, flip, session_ok)
    allowed = len(reasons) == 0
    if is_reversal or allowed:
        return SignalDecision(flip, flip, is_reversal, [])
    return SignalDecision(0, flip, False, reasons)


@dataclass
class EntryPlan:
    direction: int
    entry_ref: float       # signal bar close (indicator's entry)
    sl: float
    tp1: float
    tp2: float
    tp3: float
    risk: float            # distance entry -> SL
    score: int
    trend_score: float
    vol_ratio: float


def plan_entry(p: IndicatorParams, st: BarState, direction: int) -> Optional[EntryPlan]:
    """Port of the entry block (section 9). Returns None when the indicator would not open a trade."""
    risk_atr = st.risk_atr
    sl_distance = risk_atr * p.sl_mult
    if not sl_distance > 0:
        return None
    close, low, high = st.close, st.low, st.high

    if direction == 1:
        sl_atr = close - sl_distance
        sl_wick = min(low - risk_atr * WICK_BUFFER_ATR, close - risk_atr * WICK_MIN_ATR)
        st_lower = st.st_lower if st.st_lower is not None else close
        sl_trend = min(st_lower, close - risk_atr * WICK_MIN_ATR)
        sl = sl_atr if p.sl_mode == SL_ATR else sl_wick if p.sl_mode == SL_WICK else sl_trend
        risk = close - sl
        if not risk > 0:
            return None
        return EntryPlan(1, close, sl, close + risk * p.tp1_mult, close + risk * p.tp2_mult,
                         close + risk * p.tp3_mult, risk, st.signal_score, st.trend_score, st.vol_ratio)

    if direction == -1:
        sl_atr = close + sl_distance
        sl_wick = max(high + risk_atr * WICK_BUFFER_ATR, close + risk_atr * WICK_MIN_ATR)
        st_upper = st.st_upper if st.st_upper is not None else close
        sl_trend = max(st_upper, close + risk_atr * WICK_MIN_ATR)
        sl = sl_atr if p.sl_mode == SL_ATR else sl_wick if p.sl_mode == SL_WICK else sl_trend
        risk = sl - close
        if not risk > 0:
            return None
        return EntryPlan(-1, close, sl, close - risk * p.tp1_mult, close - risk * p.tp2_mult,
                         close - risk * p.tp3_mult, risk, st.signal_score, st.trend_score, st.vol_ratio)
    return None
