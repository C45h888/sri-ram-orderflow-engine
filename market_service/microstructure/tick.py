"""Frozen per-instrument tick sizes.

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

from decimal import Decimal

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
