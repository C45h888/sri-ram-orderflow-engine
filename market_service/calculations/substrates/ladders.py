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

from market_service.microstructure.fitting_common import ARITHMETIC
from market_service.microstructure.tick import band_edges


def absorption_ladder(bids: Iterable[Sequence[float]], price: float, count: int = 15) -> list[dict]:
    """Cumulative nearest bids below price — how much passive bid is beneath."""
    near = sorted(
        ((float(p), float(q)) for p, q in bids if float(p) < price),
        key=lambda level: level[0], reverse=True,
    )
    cum = 0.0
    out: list[dict] = []
    for p, q in near[:count]:
        cum += q
        out.append({"price": p, "qty": q, "cum_qty": cum})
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
    bids = [(float(p), float(q)) for p, q in bids]
    tight_lo, tight_hi = keystone - tol, keystone + tol
    floor_lo = keystone - 6 * tol
    above_hi = keystone + 3 * tol

    tight_levels = sorted((p, q) for p, q in bids if tight_lo <= p <= tight_hi)
    cum_qty = 0.0
    cum_notional = 0.0
    tight_rows: list[dict] = []
    for p, q in tight_levels:
        cum_qty += q
        cum_notional += p * q
        tight_rows.append({"price": p, "qty": q, "cum_qty": cum_qty,
                           "cum_notional": cum_notional})

    below = [{"price": p, "qty": q, "notional": p * q}
             for p, q in sorted(bids) if floor_lo <= p < keystone]
    k_round = round(keystone, 4)
    exact = [{"price": p, "qty": q, "notional": p * q}
             for p, q in sorted(bids) if round(p, 4) == k_round]
    above = [{"price": p, "qty": q, "notional": p * q}
             for p, q in sorted(bids) if keystone < p <= above_hi]

    return {
        "keystone": keystone,
        "tol": tol,
        "tight": {
            "lo": tight_lo, "hi": tight_hi,
            "levels": tight_rows,
            "total_qty": cum_qty,
            "total_notional": cum_notional,
        },
        "below": below,
        "at": exact,
        "above": above,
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
    asks = [(float(p), float(q)) for p, q in asks]
    # Generate edges on the decimal grid. Repeated binary increments can
    # put exact boundary prices into the preceding bucket.
    with localcontext(ARITHMETIC):
        start = Decimal(str(price))
        width = Decimal(str(step))
        limit = start + max_buckets * width if hi_limit is None else Decimal(str(hi_limit))
        edges = band_edges(start, limit, width)

    zones: list[dict] = []
    cum_notional = 0.0
    total_qty = 0.0
    for z, z_hi in zip(edges, edges[1:]):
        levels = [(p, q) for p, q in asks if z <= p < z_hi]
        qty = sum(q for _, q in levels)
        notional = sum(p * q for p, q in levels)
        cum_notional += notional
        total_qty += qty
        zones.append({"lo": z, "hi": z_hi, "n_levels": len(levels),
                      "qty": qty, "notional": notional,
                      "cum_notional": cum_notional})

    return {
        "price": price,
        "hi_limit": float(limit),
        "step": step,
        "zones": zones,
        "total_qty": total_qty,
        "total_notional": cum_notional,
    }
