"""Pure microprice measurement (Track D1, theory §4).

Frozen definition MICROPRICE_ESTIMATOR="microprice-v1":
  M    = (bid + ask) / 2
  P_mu = (ask*qBid + bid*qAsk) / (qBid + qAsk)
  D_mu = P_mu - M

Decimal-only. Zero-queue -> None (NULL, never 0). Crossed/locked books are
refused by BestQuoteState.validate(); dict-replay callers that bypass
validation must treat a None return as not-provided.
"""

from __future__ import annotations

from decimal import Decimal, localcontext

from .contracts import BestQuoteState
from .fitting_common import ARITHMETIC

MICROPRICE_ESTIMATOR = "microprice-v1"
SKEW_VERSION = "skew-v2"
_BPS = Decimal(10000)


def mid(quote: BestQuoteState) -> Decimal:
    """Best-quote midprice (bid+ask)/2."""
    return (quote.bid_price + quote.ask_price) / Decimal(2)


def microprice(quote: BestQuoteState) -> Decimal | None:
    """Size-weighted microprice, or None when total top-queue is zero."""
    total = quote.bid_qty + quote.ask_qty
    if total == 0:
        return None
    return (quote.ask_price * quote.bid_qty + quote.bid_price * quote.ask_qty) / total


def displacement(quote: BestQuoteState) -> Decimal | None:
    """Microprice displacement D_mu = P_mu - M, or None when undefined."""
    quote.validate()
    mu = microprice(quote)
    if mu is None:
        return None
    return mu - mid(quote)


def queue_skew_bps(
    bid: Decimal, bid_qty: Decimal, ask: Decimal, ask_qty: Decimal,
) -> Decimal | None:
    """Basis-point displacement from best prices and sizes, or null if unusable.

    Factoring the spread and queue difference avoids subtracting nearly equal
    prices. A measured balanced queue has zero skew. An empty book has none.
    """
    if (not all(v.is_finite() for v in (bid, bid_qty, ask, ask_qty))
            or not 0 < bid < ask or bid_qty < 0 or ask_qty < 0):
        return None
    with localcontext(ARITHMETIC):
        total = bid_qty + ask_qty
        if not total:
            return None
        return _BPS * (ask - bid) * (bid_qty - ask_qty) / ((ask + bid) * total)


def displacement_bps(quote: BestQuoteState) -> Decimal | None:
    """D_mu expressed in basis points of mid, or None when undefined."""
    quote.validate()
    return queue_skew_bps(quote.bid_price, quote.bid_qty, quote.ask_price, quote.ask_qty)
