"""Shared order-book marshalling helpers for worker probes and computes."""

from __future__ import annotations

from typing import Any


def pairs(
    levels: Any,
    *,
    depth: int | None = None,
    as_list: bool = False,
) -> list[Any]:
    """Convert raw ``[[price, qty], ...]`` rows into float pairs.

    Malformed rows are skipped exactly as the per-worker helpers did. When
    ``depth`` is given the source is sliced first (matching the OI/tape
    adapters); ``as_list`` preserves the OI worker's list-of-lists shape.
    """
    source = levels or ()
    if depth is not None:
        source = source[:depth]
    out: list[Any] = []
    for row in source:
        try:
            price, qty = float(row[0]), float(row[1])
        except (TypeError, ValueError, IndexError):
            continue
        out.append([price, qty] if as_list else (price, qty))
    return out


def mid(
    bids: list[Any],
    asks: list[Any],
    *,
    require_both: bool = False,
) -> float | None:
    """Return the best-quote midpoint, with the plane's one-sided fallback."""
    if bids and asks:
        return (bids[0][0] + asks[0][0]) / 2.0
    if require_both:
        return None
    if bids:
        return bids[0][0]
    if asks:
        return asks[0][0]
    return None
