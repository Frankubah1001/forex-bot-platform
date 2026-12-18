from __future__ import annotations

from dataclasses import dataclass

from forex_bot.shared.models import Candle, TrendState


@dataclass(frozen=True)
class TechnicalSnapshot:
    price: float
    ema_fast: float
    ema_slow: float
    adx: float
    rsi: float
    atr: float
    trend_state: TrendState


def compute_sma(values: list[float], period: int) -> float:
    if len(values) < period or period <= 0:
        raise ValueError(f"Need at least {period} data points for SMA.")
    return sum(values[-period:]) / period


def compute_ema(values: list[float], period: int) -> float:
    if len(values) < period or period <= 0:
        raise ValueError(f"Need at least {period} data points for EMA.")
    k = 2.0 / (period + 1)
    ema = sum(values[:period]) / period
    for v in values[period:]:
        ema = (v * k) + (ema * (1.0 - k))
    return ema


def compute_rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) < period + 1:
        return 50.0
    gains: list[float] = []
    losses: list[float] = []
    for i in range(1, len(closes)):
        delta = closes[i] - closes[i - 1]
        gains.append(max(delta, 0.0))
        losses.append(max(-delta, 0.0))

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def compute_atr(candles: list[Candle], period: int = 14) -> float:
    if len(candles) < 2:
        return 0.0
    trs: list[float] = []
    for i in range(1, len(candles)):
        prev_close = candles[i - 1].close
        c = candles[i]
        tr = max(c.high - c.low, abs(c.high - prev_close), abs(c.low - prev_close))
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / len(window)


def compute_adx(candles: list[Candle], period: int = 14) -> float:
    """Wilder-smoothed Average Directional Index (ADX) to objectively distinguish trends vs. sideways."""
    if len(candles) < period * 2:
        return 0.0

    tr_list: list[float] = []
    plus_dm: list[float] = []
    minus_dm: list[float] = []

    for i in range(1, len(candles)):
        cur, prev = candles[i], candles[i - 1]
        up_move = cur.high - prev.high
        down_move = prev.low - cur.low
        plus_dm.append(up_move if (up_move > down_move and up_move > 0) else 0.0)
        minus_dm.append(down_move if (down_move > up_move and down_move > 0) else 0.0)
        tr_list.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))

    sm_tr = sum(tr_list[:period])
    sm_plus = sum(plus_dm[:period])
    sm_minus = sum(minus_dm[:period])

    dx_values: list[float] = []
    for i in range(period, len(tr_list)):
        sm_tr = sm_tr - (sm_tr / period) + tr_list[i]
        sm_plus = sm_plus - (sm_plus / period) + plus_dm[i]
        sm_minus = sm_minus - (sm_minus / period) + minus_dm[i]
        if sm_tr == 0:
            dx_values.append(0.0)
            continue
        plus_di = 100.0 * (sm_plus / sm_tr)
        minus_di = 100.0 * (sm_minus / sm_tr)
        denom = plus_di + minus_di
        dx_values.append(0.0 if denom == 0 else 100.0 * abs(plus_di - minus_di) / denom)

    if len(dx_values) < period:
        return sum(dx_values) / len(dx_values) if dx_values else 0.0

    adx = sum(dx_values[:period]) / period
    for dx in dx_values[period:]:
        adx = ((adx * (period - 1)) + dx) / period
    return adx


def analyze_technicals(
    candles: list[Candle],
    fast_ema_period: int = 9,
    slow_ema_period: int = 21,
    adx_period: int = 14,
    rsi_period: int = 14,
    atr_period: int = 14,
    adx_trend_threshold: float = 25.0,
    adx_neutral_threshold: float = 20.0,
) -> TechnicalSnapshot:
    if len(candles) < max(slow_ema_period, adx_period * 2):
        raise ValueError("Insufficient candle history for technical analysis.")

    closes = [c.close for c in candles]
    price = closes[-1]
    ema_fast = compute_ema(closes, fast_ema_period)
    ema_slow = compute_ema(closes, slow_ema_period)
    adx = compute_adx(candles, adx_period)
    rsi = compute_rsi(closes, rsi_period)
    atr = compute_atr(candles, atr_period)

    if adx < adx_neutral_threshold:
        trend = TrendState.SIDEWAYS
    elif adx >= adx_trend_threshold and price > ema_fast > ema_slow:
        trend = TrendState.UPTREND
    elif adx >= adx_trend_threshold and price < ema_fast < ema_slow:
        trend = TrendState.DOWNTREND
    else:
        trend = TrendState.SIDEWAYS

    return TechnicalSnapshot(
        price=price,
        ema_fast=round(ema_fast, 6),
        ema_slow=round(ema_slow, 6),
        adx=round(adx, 2),
        rsi=round(rsi, 2),
        atr=round(atr, 6),
        trend_state=trend,
    )
