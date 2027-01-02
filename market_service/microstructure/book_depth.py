"""Quantity and quote notional over price intervals on one normalized book side."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import Iterable, Iterator, Sequence
from decimal import Decimal, Inexact, InvalidOperation, localcontext
from typing import NamedTuple

from .contracts import decimal
from .fitting_common import ARITHMETIC


class DepthTotal(NamedTuple):
    count: int
    qty: Decimal
    notional: Decimal


class BookDepth:
    """Index a frozen side once, retaining input order separately for stable ties.

    Prefix differences answer a closed window or a half-open band in logarithmic
    time without repeatedly scanning the book. Refuse precision loss in a prefix
    because subtracting it later could erase the quantity of an entire level.
    """

    def __init__(self, levels: Iterable[Sequence[float]]):
        try:
            self.levels = tuple((decimal(p), decimal(q)) for p, q in levels)
        except InvalidOperation as exc:
            raise ValueError("book levels require numeric price and quantity") from exc
        if any(not p.is_finite() or p <= 0 or not q.is_finite() or q < 0 for p, q in self.levels):
            raise ValueError("invalid book price or quantity")
        self._prices: list[Decimal] = []
        self._qty = [Decimal(0)]
        self._notional = [Decimal(0)]
        with localcontext(ARITHMETIC) as ctx:
            ctx.traps[Inexact] = True
            for p, q in sorted(self.levels):
                self._prices.append(p)
                self._qty.append(self._qty[-1] + q)
                self._notional.append(self._notional[-1] + p * q)

    def _total(self, start: int, end: int) -> DepthTotal:
        with localcontext(ARITHMETIC):
            return DepthTotal(end - start, self._qty[end] - self._qty[start],
                              self._notional[end] - self._notional[start])

    def closed(self, lo: Decimal, hi: Decimal) -> DepthTotal:
        """Measure inclusive [lo, hi], including repeated prices on either edge."""
        if lo > hi:
            raise ValueError("reversed depth window")
        return self._total(bisect_left(self._prices, lo), bisect_right(self._prices, hi))

    def bands(self, edges: Sequence[float]) -> Iterator[DepthTotal]:
        """Measure adjacent [lo, hi) ranges on the bounded price grid."""
        if not edges:
            return
        left = decimal(edges[0])
        start = bisect_left(self._prices, left)
        for edge in edges[1:]:
            right = decimal(edge)
            if right <= left:
                raise ValueError("depth edges must be strictly increasing")
            end = bisect_left(self._prices, right, lo=start)
            yield self._total(start, end)
            start, left = end, right
