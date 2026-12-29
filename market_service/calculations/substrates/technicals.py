"""Technicals substrate — time-series technical primitives.

EMA structure, wick-rejection against EMA levels, ATR-as-percent-of-close,
and OLS slope / drift on trailing windows. Pure math: takes normalized closes
and kline series, returns deterministic structures. The large-print tape
classifiers (tiered_large_flow, seller_aggression_classify) live in the
``large_print`` substrate, not here — this substrate owns time-series math
only.

Lifted from legacy exploratory tools (sol_deep_monitor) into the canonical
calculations layer so the EMA / visual-rejection thesis and ATR scaling are
reusable across assets instead of being hard-coded to one SOL session.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal, localcontext

from market_service.microstructure.fitting_common import ARITHMETIC

EMA_PERIODS_DEFAULT = (9, 21, 50, 200)


def _finite(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def trailing_closes(klines: Sequence[Sequence[float]]) -> list[float]:
    """Consecutive supplied closes through the latest bar, never across a missing close."""
    closes = []
    for row in klines:
        close = _finite(row[4]) if isinstance(row, (list, tuple)) and len(row) >= 5 else None
        if close is None or close <= 0:
            closes.clear()
        else:
            closes.append(close)
    return closes


def ema(values: Sequence[float], period: int) -> float | None:
    """SMA-seeded exponential moving average of a complete finite sequence."""
    if type(period) is not int or period <= 0 or not values or len(values) < period:
        return None
    series = [_finite(v) for v in values]
    if None in series:
        return None
    k = 2 / (period + 1)
    value = math.fsum(series[:period]) / period
    for v in series[period:]:
        value += (v - value) * k
    return value


def atr_pct_from_klines(
    klines: Sequence[Sequence[float]],
    period: int = 14,
) -> float | None:
    """ATR as a percent of the last close from a Binance kline series.

    ``klines`` is a sequence of Binance candles in the documented shape:
    ``[open_time, open, high, low, close, volume, ...]``. Returns the
    ``period``-bar SMA of true-range expressed as a percent of the most
    recent close (so 1.5 = 1.5% daily ATR). Returns None when fewer
    than ``period + 1`` candles are available.

    True range per bar is ``max(high - low, |high - prev_close|, |low - prev_close|)``.
    The percent expression makes the result comparable across instruments
    and price regimes (used by ``default_wall_band`` in the wall adapter
    to scale band widths with volatility).
    """
    if type(period) is not int or period <= 0 or not klines or len(klines) <= period:
        return None
    # True range needs a preceding close for every one of the period bars.
    # Filtering first can splice non-adjacent bars and hide a missing close.
    candles = klines[-period - 1:]
    ranges = []
    previous = None
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            return None
        opening, high, low, close = map(_finite, row[1:5])
        if (None in (opening, high, low, close) or low <= 0
                or not low <= opening <= high or not low <= close <= high):
            return None
        if previous is not None:
            ranges.append(max(high - low, abs(high - previous), abs(low - previous)))
        previous = close
    return math.fsum(ranges) / period / previous * 100.0


def _trailing_values(values: Sequence[float], n: int) -> list[Decimal] | None:
    if not values or len(values) < n:
        return None
    window = [_finite(v) for v in values[-n:]]
    if None in window:
        return None
    return [Decimal(str(v)) for v in window]


def trend_slope(values: Sequence[float], n: int = 3) -> float | None:
    """OLS slope of the last ``n`` values vs integer index (1..n).

    Returns the per-step slope in raw units. Useful for ``n``-bar
    trends on TBR / OI / funding / top-trader series. Positive slope
    = rising, negative = falling, zero = flat. Returns None if fewer
    than ``n`` finite values are available.

    The slope is scaled to per-step (per-bar) units, not per-window, so
    a slope of ``+0.02`` over ``n=3`` means ``+0.02`` per bar (not
    ``+0.06`` over the 3-bar window). Callers wanting window-total
    change should multiply by ``n - 1``.
    """
    if type(n) is not int or n < 2:
        raise ValueError("n must be >= 2 for OLS slope")
    y = _trailing_values(values, n)
    if y is None:
        return None
    # Twice-centered integer indices sum to zero, so the intercept cancels.
    with localcontext(ARITHMETIC):
        weights = [2 * i - (n - 1) for i in range(n)]
        numerator = sum(w * (v - y[0]) for w, v in zip(weights, y))
        return float(2 * numerator / sum(w * w for w in weights))


def trend_drift(values: Sequence[float], n: int = 3) -> float | None:
    """Last minus first of the trailing n bars, withheld on incomplete windows."""
    if type(n) is not int or n <= 1:
        return None
    window = _trailing_values(values, n)
    if window is None:
        return None
    with localcontext(ARITHMETIC):
        return float(window[-1] - window[0])


def ema_series(values: Sequence[float], periods: Sequence[int] = EMA_PERIODS_DEFAULT) -> dict[str, float]:
    """Return {emaN: value} for each period that has enough data."""
    out: dict[str, float] = {}
    for p in periods:
        v = ema(values, p)
        if v is not None:
            out[f"ema{p}"] = round(v, 6)
    return out


def ema_position(values: Sequence[float], periods: Sequence[int] = EMA_PERIODS_DEFAULT,
                 last_price: float | None = None) -> dict[str, str]:
    """Classify the latest close as ABOVE / BELOW each EMA (None if no signal).

    ``last_price`` defaults to the final close in ``values``.
    """
    if not values:
        return {}
    ref = values[-1] if last_price is None else last_price
    return {f"ema{p}": ("ABOVE" if ref > v else "BELOW")
            for p in periods if (v := ema(values, p)) is not None}


def wick_rejections(high: float, low: float, close: float, emas: Sequence[float],
                    prefix: str = "") -> list[str]:
    """Detect wick rejections of EMA levels on one candle.

    upper rejection: price wicked above the level but closed below it.
    lower rejection: price wicked below the level but closed above it.
    Each returned label is ``<prefix>_<rounded>_upper_wick_reject`` (or lower).
    """
    rejects: list[str] = []
    for v in emas:
        tag = f"{prefix}_{v:.0f}" if prefix else f"{v:.0f}"
        if high > v and close < v:
            rejects.append(f"{tag}_upper_wick_reject")
        if low < v and close > v:
            rejects.append(f"{tag}_lower_wick_reject")
    return rejects
