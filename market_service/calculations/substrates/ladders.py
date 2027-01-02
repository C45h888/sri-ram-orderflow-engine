"""Ladders substrate — cumulative bid/ask stacks above/below a price.

absorption ladder (cumulative nearest bids beneath price), keystone bid stack
(below / at / above keystone decomposition), and the ask-wall ladder (per-
bucket ask depth above price with cumulative notional).

Boards are lists of ``(price, qty)`` pairs.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from decimal import Decimal, localcontext
from typing import Any

from market_service.microstructure.book_depth import BookDepth
from market_service.microstructure.contracts import decimal
from market_service.microstructure.fitting_common import ARITHMETIC
from market_service.microstructure.tick import band_edges


def absorption_ladder(bids: Iterable[Sequence[float]], price: float, count: int = 15) -> list[dict]:
    """Cumulative nearest bids below price — how much passive bid is beneath."""
    limit = decimal(price)
    near = sorted(((decimal(p), decimal(q)) for p, q in bids if decimal(p) < limit),
                  key=lambda level: level[0], reverse=True)
    cum = Decimal(0)
    out: list[dict] = []
    with localcontext(ARITHMETIC):
        for p, q in near[:count]:
            cum += q
            out.append({"price": float(p), "qty": float(q), "cum_qty": float(cum)})
    return out


def keystone_bid_stack(bids: Iterable[Sequence[float]], keystone: float,
                       tol: float = 0.05) -> dict[str, Any]:
    """Cumulative bid stack around the keystone price.

    Returns per-level cumulative qty + notional inside the tight zone
    ``[keystone - tol, keystone + tol]``, plus the below / at / above
    keystone decomposition (floor area ``keystone - 6*tol`` up to the
    keystone, exact match at the keystone, and the next defence band above
    up to ``keystone + 3*tol``). Legacy source: deep_keystone.py:104-200.

    Boards are lists of ``(price, qty)`` pairs.
    """
    center, width = decimal(keystone), decimal(tol)
    if width < 0:
        raise ValueError("tol must be non-negative")
    below, exact, above, tight = [], [], [], []
    with localcontext(ARITHMETIC):
        lo, hi = center - width, center + width
        floor, ceiling = center - 6 * width, center + 3 * width
        qty = notional = Decimal(0)
        for p, q in sorted((decimal(p), decimal(q)) for p, q in bids):
            if not floor <= p <= ceiling:
                continue
            level = {"price": float(p), "qty": float(q)}
            section = below if p < center else above if p > center else exact
            section.append({**level, "notional": float(p * q)})
            if lo <= p <= hi:
                qty += q
                notional += p * q
                tight.append({**level, "cum_qty": float(qty), "cum_notional": float(notional)})

    return {
        "keystone": keystone, "tol": tol,
        "tight": {
            "lo": float(lo), "hi": float(hi), "levels": tight,
            "total_qty": float(qty), "total_notional": float(notional),
        },
        "below": below, "at": exact, "above": above,
    }


def ask_wall_ladder(
    asks: Iterable[Sequence[float]],
    price: float,
    hi_limit: float | None = None,
    step: float = 0.05,
    max_buckets: int = 60,
) -> dict[str, Any]:
    """Ask-wall ladder: per-bucket ask depth above price with cumulative notional.

    Half-open buckets of width ``step`` starting at ``price``. The final start
    may equal ``hi_limit`` (default: ``price + max_buckets * step``). Each bucket reports level
    count, qty, notional, and the running cumulative notional. Legacy
    source: wall_analysis.py:83-112.

    Boards are lists of ``(price, qty)`` pairs.
    """
    if step <= 0:
        raise ValueError("step must be positive")
    # Generate edges on the decimal grid. Repeated binary increments can
    # put exact boundary prices into the preceding bucket.
    with localcontext(ARITHMETIC):
        start = Decimal(str(price))
        width = Decimal(str(step))
        limit = start + max_buckets * width if hi_limit is None else Decimal(str(hi_limit))
        edges = band_edges(start, limit, width)

    zones: list[dict] = []
    cum_notional = total_qty = Decimal(0)
    with localcontext(ARITHMETIC):
        for i, depth in enumerate(BookDepth(asks).bands(edges)):
            cum_notional += depth.notional
            total_qty += depth.qty
            zones.append({"lo": edges[i], "hi": edges[i + 1], "n_levels": depth.count,
                          "qty": float(depth.qty), "notional": float(depth.notional),
                          "cum_notional": float(cum_notional)})

    return {
        "price": price,
        "hi_limit": float(limit),
        "step": step,
        "zones": zones,
        "total_qty": float(total_qty),
        "total_notional": float(cum_notional),
    }
