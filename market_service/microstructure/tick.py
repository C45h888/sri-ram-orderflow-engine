"""Frozen per-instrument tick sizes and decimal price-grid arithmetic.

Source: Binance public ``exchangeInfo`` ``PRICE_FILTER.tickSize`` for the
trading instruments below. ``ticks-v2`` records the 2026-12-21 verification
that corrected ETHUSDT and SOLUSDT USD-M from 0.10 to 0.01. The version is
part of the provenance: consumers must compare any stored evidence tick size
before reusing it under this table.

Frozen: adding or correcting a symbol/venue requires a table edit, a version
change and a test, never a caller-supplied float. Unknown symbol/venue ->
KeyError (refuse, never guess).
"""

from __future__ import annotations

import math
from decimal import Decimal, localcontext

from .fitting_common import ARITHMETIC

_MAX_PRICE_BANDS = 10_000

TICK_TABLE_VERSION = "ticks-v2"
TICK_TABLE_OBSERVED_AT_MS = 1_797_863_517_136
TICK_TABLE_SOURCES: dict[str, str] = {
    "spot": "https://api.binance.com/api/v3/exchangeInfo",
    "futures": "https://fapi.binance.com/fapi/v1/exchangeInfo",
}
TICK_TABLE_PRICE_UNITS: dict[tuple[str, str], str] = {
    ("BTCUSDT", "spot"): "USDT",
    ("ETHUSDT", "spot"): "USDT",
    ("SOLUSDT", "spot"): "USDT",
    ("BTCUSDT", "futures"): "USDT",
    ("ETHUSDT", "futures"): "USDT",
    ("SOLUSDT", "futures"): "USDT",
}

TICK_TABLE: dict[tuple[str, str], Decimal] = {
    ("BTCUSDT", "spot"): Decimal("0.01"),
    ("ETHUSDT", "spot"): Decimal("0.01"),
    ("SOLUSDT", "spot"): Decimal("0.01"),
    ("BTCUSDT", "futures"): Decimal("0.10"),
    ("ETHUSDT", "futures"): Decimal("0.01"),
    ("SOLUSDT", "futures"): Decimal("0.01"),
}


def resolve_tick_size(symbol: str, venue: str) -> Decimal:
    """Frozen tick lookup. Raises KeyError on unknown instrument."""
    key = (symbol.upper(), venue)
    try:
        return TICK_TABLE[key]
    except KeyError:
        raise KeyError(
            f"no frozen tick for {key} ({TICK_TABLE_VERSION}); "
            "add it explicitly, never default"
        ) from None


def nearest_bucket(price: float | Decimal, step: float) -> float:
    """Round a normalized price to the nearest analysis bucket, ties to even.

    Step is the caller's analysis width. It never overrides the venue tick.
    Use the decimal spelling of the inputs before division to preserve ties.
    """
    if (isinstance(price, bool) or isinstance(step, bool)
            or not math.isfinite(price) or not math.isfinite(step) or step <= 0):
        raise ValueError("price must be finite and step finite and positive")
    with localcontext(ARITHMETIC):
        width = Decimal(str(step))
        result = float(round(Decimal(str(price)) / width) * width)
    if not math.isfinite(result):
        raise ValueError("bucket outside finite price range")
    return result


def offset_price(price: float, offset: float) -> float:
    """Shift a price on its decimal scale before returning to float comparisons."""
    if any(isinstance(v, bool) or not math.isfinite(v) for v in (price, offset)):
        raise ValueError("price and offset must be finite")
    with localcontext(ARITHMETIC):
        result = float(Decimal(str(price)) + Decimal(str(offset)))
    if not math.isfinite(result):
        raise ValueError("shifted price outside finite range")
    return result


def band_edges(start: Decimal, last_start: Decimal, step: Decimal) -> list[float]:
    """Half-open band edges from start through the last allowed band start.

    All bands share endpoints. Fail before allocating a pathological grid or
    returning bands that collapse to zero width on the float output surface.
    """
    if not all(x.is_finite() for x in (start, last_start, step)) or step <= 0:
        raise ValueError("finite endpoints and positive step are required")
    if last_start < start:
        return []
    with localcontext(ARITHMETIC):
        span = last_start - start
        if span >= step * _MAX_PRICE_BANDS:
            raise ValueError("price grid exceeds band budget")
        count = int(span // step) + 1
        edges = [float(start + i * step) for i in range(count + 1)]
    if not all(math.isfinite(x) for x in edges) or any(a >= b for a, b in zip(edges, edges[1:])):
        raise ValueError("grid cannot be represented as distinct finite prices")
    return edges
