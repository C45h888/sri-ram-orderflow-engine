"""Exact taker-side quantities and quote notionals over normalized prints.

One accumulator per requested bucket. Keep side totals in Decimal through
subtraction and division, converting once at each float output boundary.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext

from .contracts import decimal
from .fitting_common import ARITHMETIC
from .tick import nearest_bucket


@dataclass(slots=True)
class TradeTotals:
    """Reduce only finite normalized prints with a known maker side."""

    buy: Decimal = Decimal(0)
    sell: Decimal = Decimal(0)
    buy_quote: Decimal = Decimal(0)
    sell_quote: Decimal = Decimal(0)
    buy_n: int = 0
    sell_n: int = 0

    def add(self, trade: dict) -> tuple[Decimal, Decimal]:
        """Accumulate one print and return its price and quantity for per-print statistics."""
        try:
            price = decimal(trade["price"])
            qty = decimal(trade["qty"])
        except (InvalidOperation, KeyError) as exc:
            raise ValueError("trade requires numeric price and quantity") from exc
        sell = trade.get("is_buyer_maker")
        if (not price.is_finite() or price <= 0 or not qty.is_finite() or qty < 0
                or type(sell) is not bool):
            raise ValueError("invalid trade price, quantity or maker side")
        with localcontext(ARITHMETIC):
            if sell:
                self.sell += qty
                self.sell_quote += qty * price
                self.sell_n += 1
            else:
                self.buy += qty
                self.buy_quote += qty * price
                self.buy_n += 1
        return price, qty

    @property
    def net(self) -> float:
        with localcontext(ARITHMETIC):
            return float(self.buy - self.sell)

    @property
    def net_quote(self) -> float:
        with localcontext(ARITHMETIC):
            return float(self.buy_quote - self.sell_quote)

    @property
    def buy_share(self) -> float | None:
        with localcontext(ARITHMETIC):
            total = self.buy + self.sell
            return float(self.buy / total) if total else None


def price_totals(trades: Iterable[dict], step: float) -> dict[float, TradeTotals]:
    """Aggregate the selected prints using the shared price-grid convention."""
    if step <= 0:
        raise ValueError("bucket_size must be positive")
    totals: dict[float, TradeTotals] = defaultdict(TradeTotals)
    for trade in trades:
        level = nearest_bucket(decimal(trade["price"]), step)
        totals[level].add(trade)
    return dict(totals)
