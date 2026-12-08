"""Closed-candle-only trend signal calculation.

This is a deterministic signal component, not evidence of a profitable strategy.
"""
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Signal:
    action: str
    reason: str
    candle_ts: int


@dataclass(frozen=True)
class SignalDetail:
    """A trend signal plus the EMA values behind it (M-01 trace).

    The raw action/reason alone cannot be replayed: a later reader cannot
    tell whether a cross was real or an artefact of slightly different
    candle data. Recording the fast/slow EMA at the last two closed
    candles makes the cross checkable from the stored snapshot.
    """

    action: str
    reason: str
    candle_ts: int
    ema_fast_last: float | None
    ema_slow_last: float | None
    ema_fast_prev: float | None
    ema_slow_prev: float | None
    closed_count: int


def ema(values: list[float], period: int) -> list[float]:
    if isinstance(period, bool) or not isinstance(period, int) or period <= 0:
        raise ValueError("period must be a positive integer")
    numbers = [float(value) for value in values]
    if any(not math.isfinite(value) or value <= 0 for value in numbers):
        raise ValueError("EMA inputs must be finite positive prices")
    if len(numbers) < period:
        return []
    alpha = 2 / (period + 1)
    out = [sum(numbers[:period]) / period]
    for value in numbers[period:]:
        out.append(alpha * value + (1 - alpha) * out[-1])
    return out


def closed_candles(raw_candles: list[list[str]]) -> list[list[str]]:
    """Validate newest-first OKX rows and return confirmed rows oldest-first."""
    if not isinstance(raw_candles, list):
        raise ValueError("candles must be a list")
    previous_ts = None
    validated = []
    for row in raw_candles:
        if not isinstance(row, (list, tuple)) or len(row) != 9:
            raise ValueError("Each OKX candle must contain exactly 9 fields")
        try:
            ts = int(row[0])
            values = [float(row[i]) for i in range(1, 5)]
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("Candle timestamp and OHLC values must be numeric") from exc
        if ts <= 0 or (previous_ts is not None and ts >= previous_ts):
            raise ValueError("OKX candle rows must be strictly newest-first with unique timestamps")
        if not all(math.isfinite(value) and value > 0 for value in values):
            raise ValueError("Candle OHLC values must be finite and positive")
        open_px, high, low, close = values
        if high < max(open_px, close, low) or low > min(open_px, close, high):
            raise ValueError("Candle OHLC range is inconsistent")
        if str(row[8]) not in {"0", "1"}:
            raise ValueError("Candle confirmation flag must be 0 or 1")
        previous_ts = ts
        validated.append(list(row))
    return [row for row in reversed(validated) if row[8] == "1"]


def trend_signal_detail(candles: list[list[str]], fast: int = 20, slow: int = 50) -> SignalDetail:
    """Trend signal with the EMA values behind it (M-01 decision trace)."""
    if (isinstance(fast, bool) or isinstance(slow, bool)
            or not isinstance(fast, int) or not isinstance(slow, int)
            or not 0 < fast < slow <= 500):
        raise ValueError("EMA periods must satisfy 0 < fast < slow <= 500")
    rows = closed_candles(candles)
    closes = [float(row[4]) for row in rows]
    candle_ts = int(rows[-1][0]) if rows else 0
    if len(closes) < slow + 1:
        return SignalDetail("hold", "insufficient_closed_candles", candle_ts,
                            None, None, None, None, len(rows))
    fast_ema, slow_ema = ema(closes, fast), ema(closes, slow)
    if fast_ema[-1] > slow_ema[-1] and fast_ema[-2] <= slow_ema[-2]:
        action, reason = "buy", "ema_bullish_cross"
    elif fast_ema[-1] < slow_ema[-1] and fast_ema[-2] >= slow_ema[-2]:
        action, reason = "sell", "ema_bearish_cross"
    else:
        action, reason = "hold", "no_crossover"
    return SignalDetail(action, reason, candle_ts,
                        fast_ema[-1], slow_ema[-1], fast_ema[-2], slow_ema[-2],
                        len(rows))


def trend_signal(candles: list[list[str]], fast: int = 20, slow: int = 50) -> Signal:
    detail = trend_signal_detail(candles, fast, slow)
    return Signal(detail.action, detail.reason, detail.candle_ts)


# ---------------------------------------------------------------------------
# Lengan C (Demo preregistration 2026-12-08): Bollinger + ADX.
#
# Frozen rules (preregistrasi-demo-lengan-c-bollinger-adx-2026-12-08.md):
# entry on a closed candle when close > upper Bollinger Band (30, 2.5
# sigma) AND ADX(14) > 25 AND +DI > -DI; exit on close < SMA30, or
# SL 2% / TP +6%. No trailing, no breakeven, no time stop.
# Indicator definitions replicate the head-to-head backtest script
# (backtest-head-to-head-2026-12-08.py) exactly: SMA30 + 2.5 * sample
# std (ddof=1) over the last 30 closes INCLUDING the signal candle;
# Wilder's TR/DM/ADX(14) with the first ADX as the mean of the first
# 14 DX values. Strict inequalities throughout, as in the backtest.
# ---------------------------------------------------------------------------

#: Backtest warm-up: no Bollinger+ADX signal is evaluated before the
#: 51st closed candle (the same minimum the runtime already enforces
#: as min_data_points).
BOLLINGER_ADX_MIN_CLOSED_CANDLES = 51


@dataclass(frozen=True)
class BollingerAdxDetail:
    """A Bollinger+ADX signal plus the indicator values behind it."""

    action: str
    reason: str
    candle_ts: int
    sma30_last: float | None
    bb_upper_last: float | None
    close_last: float | None
    adx_last: float | None
    plus_di_last: float | None
    minus_di_last: float | None
    closed_count: int


def bollinger_bands(closes: list[float], period: int = 30,
                    multiplier: float = 2.5) -> tuple[float, float]:
    """(SMA, upper band) over the last ``period`` closes.

    Sample standard deviation (ddof=1), exactly as the backtest's
    ``rolling(30).std(ddof=1)``; the window includes the latest close.
    """
    if (isinstance(period, bool) or not isinstance(period, int)
            or not 2 <= period <= 200):
        raise ValueError("Bollinger period must be an integer in 2..200")
    if (isinstance(multiplier, bool) or not isinstance(multiplier, (int, float))
            or not math.isfinite(multiplier) or multiplier <= 0):
        raise ValueError("Bollinger multiplier must be a finite positive number")
    numbers = [float(value) for value in closes]
    if any(not math.isfinite(value) or value <= 0 for value in numbers):
        raise ValueError("Bollinger inputs must be finite positive prices")
    if len(numbers) < period:
        raise ValueError("insufficient closes for Bollinger window")
    window = numbers[-period:]
    mean = sum(window) / period
    variance = sum((value - mean) ** 2 for value in window) / (period - 1)
    return mean, mean + multiplier * math.sqrt(variance)


def _wilder_sum(values: list[float], period: int) -> list[float | None]:
    """Wilder's smoothed sum, exactly as the backtest script.

    ``out[period]`` is the sum of ``values[1:period+1]`` (the first bar
    never contributes); later values smooth with
    ``out[i] = out[i-1] - out[i-1]/period + values[i]``. Entries before
    the first defined value are None (the backtest's NaN).
    """
    n = len(values)
    out: list[float | None] = [None] * n
    if n <= period:
        return out
    out[period] = sum(values[1:period + 1])
    for i in range(period + 1, n):
        previous = out[i - 1]
        out[i] = previous - previous / period + values[i]
    return out


def _adx_di(highs: list[float], lows: list[float], closes: list[float],
           period: int = 14) -> tuple[list[float | None], list[float | None],
                                      list[float | None]]:
    """Wilder's (ADX, +DI, -DI) series, exactly as the backtest script.

    True range and directional movement start at index 1. +DI/-DI are
    100 * smoothed DM / smoothed TR where TR > 0, else undefined.
    DX is 100 * |+DI - -DI| / (+DI + -DI) where the sum is positive,
    else undefined. The first ADX is the mean of the first 14 defined
    DX values; later values smooth with the Wilder recursion. A
    directionless market (+DI and -DI both zero, e.g. flat candles)
    yields undefined DX/ADX — DI themselves are 0.0 there.
    """
    n = len(closes)
    true_range = [0.0] * n
    plus_dm = [0.0] * n
    minus_dm = [0.0] * n
    for i in range(1, n):
        true_range[i] = max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]),
                            abs(lows[i] - closes[i - 1]))
        up = highs[i] - highs[i - 1]
        down = lows[i - 1] - lows[i]
        plus_dm[i] = up if (up > down and up > 0) else 0.0
        minus_dm[i] = down if (down > up and down > 0) else 0.0
    smoothed_tr = _wilder_sum(true_range, period)
    smoothed_plus = _wilder_sum(plus_dm, period)
    smoothed_minus = _wilder_sum(minus_dm, period)
    plus_di: list[float | None] = [None] * n
    minus_di: list[float | None] = [None] * n
    dx: list[float | None] = [None] * n
    for i in range(n):
        total = smoothed_tr[i]
        if total is not None and total > 0:
            plus_di[i] = 100.0 * smoothed_plus[i] / total
            minus_di[i] = 100.0 * smoothed_minus[i] / total
            if plus_di[i] + minus_di[i] > 0:
                dx[i] = (100.0 * abs(plus_di[i] - minus_di[i])
                         / (plus_di[i] + minus_di[i]))
    adx: list[float | None] = [None] * n
    valid = [i for i in range(n) if dx[i] is not None]
    if len(valid) > 14:
        first = valid[13]
        adx[first] = sum(dx[i] for i in valid[:14]) / 14
        for k in range(first + 1, n):
            if dx[k] is not None and adx[k - 1] is not None:
                adx[k] = adx[k - 1] - adx[k - 1] / period + dx[k] / period
    return adx, plus_di, minus_di


def bollinger_adx_signal(candles: list[list[str]], bb_period: int = 30,
                         bb_mult: float = 2.5, adx_period: int = 14,
                         adx_threshold: float = 25.0) -> Signal:
    """Bollinger+ADX buy/hold signal (Lengan C).

    Delegates to bollinger_adx_signal_detail; the Signal is built from
    the same detail object, so the two cannot diverge.
    """
    detail = bollinger_adx_signal_detail(
        candles, bb_period, bb_mult, adx_period, adx_threshold)
    return Signal(detail.action, detail.reason, detail.candle_ts)


def bollinger_adx_signal_detail(candles: list[list[str]], bb_period: int = 30,
                                bb_mult: float = 2.5, adx_period: int = 14,
                                adx_threshold: float = 25.0) -> BollingerAdxDetail:
    """Bollinger+ADX entry signal with the indicator values behind it.

    Buy only when, on the latest closed candle, close is above the
    upper Bollinger Band AND ADX is strictly above ``adx_threshold``
    AND +DI is strictly above -DI. Anything else is a hold, with a
    reason naming the first gate that failed (breakout, ADX defined,
    ADX threshold, DI dominance) — so a signal rejected by ADX is
    recorded with its reason, as the Demo preregistration requires.
    Fewer than 51 closed candles is a hold: the backtest warm-up.
    """
    if (isinstance(bb_period, bool) or not isinstance(bb_period, int)
            or not 2 <= bb_period <= 200):
        raise ValueError("Bollinger period must be an integer in 2..200")
    if (isinstance(adx_period, bool) or not isinstance(adx_period, int)
            or not 2 <= adx_period <= 200):
        raise ValueError("ADX period must be an integer in 2..200")
    if (isinstance(bb_mult, bool) or not isinstance(bb_mult, (int, float))
            or not math.isfinite(bb_mult) or bb_mult <= 0):
        raise ValueError("Bollinger multiplier must be a finite positive number")
    if (isinstance(adx_threshold, bool) or not isinstance(adx_threshold, (int, float))
            or not math.isfinite(adx_threshold) or adx_threshold <= 0):
        raise ValueError("ADX threshold must be a finite positive number")
    rows = closed_candles(candles)
    closes = [float(row[4]) for row in rows]
    candle_ts = int(rows[-1][0]) if rows else 0
    if len(rows) < BOLLINGER_ADX_MIN_CLOSED_CANDLES:
        return BollingerAdxDetail(
            "hold", "insufficient_closed_candles", candle_ts,
            None, None, None, None, None, None, len(rows))
    sma, upper = bollinger_bands(closes, bb_period, bb_mult)
    highs = [float(row[2]) for row in rows]
    lows = [float(row[3]) for row in rows]
    adx, plus_di, minus_di = _adx_di(highs, lows, closes, adx_period)
    close_last = closes[-1]
    adx_last = adx[-1]
    plus_last = plus_di[-1]
    minus_last = minus_di[-1]
    if close_last <= upper:
        action, reason = "hold", "no_bollinger_breakout"
    elif adx_last is None or plus_last is None or minus_last is None:
        action, reason = "hold", "adx_undefined"
    elif adx_last <= adx_threshold:
        action, reason = "hold", "adx_below_threshold"
    elif plus_last <= minus_last:
        action, reason = "hold", "minus_di_dominates"
    else:
        action, reason = "buy", "bollinger_adx_buy"
    return BollingerAdxDetail(action, reason, candle_ts, sma, upper,
                              close_last, adx_last, plus_last, minus_last,
                              len(rows))


def bollinger_adx_exit_signal(candles: list[list[str]],
                              bb_period: int = 30) -> tuple[bool, str]:
    """Lengan C signal exit: close below SMA30 on the latest closed candle.

    Pure function only — the runtime has no exit-evaluation path (exits
    today are the OCO SL/TP via the protection manager), so wiring this
    into the position lifecycle is a separate step before the Demo.
    """
    if (isinstance(bb_period, bool) or not isinstance(bb_period, int)
            or not 2 <= bb_period <= 200):
        raise ValueError("Bollinger period must be an integer in 2..200")
    rows = closed_candles(candles)
    if len(rows) < bb_period:
        return False, "insufficient_closed_candles"
    closes = [float(row[4]) for row in rows]
    sma = sum(closes[-bb_period:]) / bb_period
    if closes[-1] < sma:
        return True, "bollinger_exit_below_sma30"
    return False, "bollinger_exit_not_triggered"
