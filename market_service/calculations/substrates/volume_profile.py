"""Volume-profile substrate — price-bucketed volume distribution.

POC / value area / HVN / LVN from normalized trades. Lifted from legacy
``long_term_flow.py`` so the volume-profile read is a reusable canonical
primitive. Pure math over normalized trades (``ts``, ``price``, ``qty``,
``is_buyer_maker``).
"""

from __future__ import annotations

from collections.abc import Iterable

from decimal import Decimal, localcontext

from market_service.microstructure.fitting_common import ARITHMETIC
from market_service.microstructure.trade_flow import price_totals

VALUE_AREA_RATIO = 0.70  # share of total volume that defines the value area


def build_volume_profile(trades: Iterable[dict], bucket_size: float = 0.05) -> dict[str, dict]:
    """Aggregate buy/sell qty and trade counts per price bucket.

    Returns {price: {buy, sell, n, buy_n, sell_n}}. Price is rounded to the
    nearest ``bucket_size`` multiple (rounded, not floored — the same bucketing
    the legacy profile used).
    """
    return {
        repr(price): {"price": price, "buy": float(t.buy), "sell": float(t.sell),
                      "n": t.buy_n + t.sell_n, "buy_n": t.buy_n, "sell_n": t.sell_n}
        for price, t in price_totals(trades, bucket_size).items()
    }


def volume_profile_summary(buckets: dict[str, dict]) -> dict | None:
    """Rank by observed volume, retaining input order on ties and price precision at cutoffs."""
    if not buckets:
        return None
    with localcontext(ARITHMETIC):
        levels = [(float(d["price"]), Decimal(str(d["buy"])) + Decimal(str(d["sell"])))
                  for d in buckets.values()]
        total = sum(volume for _, volume in levels)
        if total <= 0:
            return None
        levels.sort(key=lambda level: level[1], reverse=True)
        cumulative = Decimal(0)
        area = []
        for price, volume in levels:
            area.append(price)
            cumulative += volume
            if cumulative >= total * Decimal(str(VALUE_AREA_RATIO)):
                break
        # Include every tie at the top-decile boundary.
        high = levels[max(1, len(levels) // 10) - 1][1]
        low = total * Decimal("0.3")
        prices = [price for price, _ in levels]
        return {
            "total_volume": float(total), "poc": levels[0][0],
            "vah": max(area), "val": min(area), "low": min(prices), "high": max(prices),
            "hvn": sorted(p for p, volume in levels if volume >= high),
            "lvn": sorted(p for p, volume in levels if volume * len(levels) < low),
            "bucket_count": len(levels),
        }


def side_split(buckets: dict[str, dict], top_n: int = 8) -> dict:
    """Top buckets by aggressive BUY volume and by SELL volume."""
    items = list(buckets.values())
    by_buy = sorted(items, key=lambda d: d["buy"], reverse=True)[:top_n]
    by_sell = sorted(items, key=lambda d: d["sell"], reverse=True)[:top_n]
    return {
        "top_buy": [{"price": float(d["price"]), "buy_qty": d["buy"],
                     "notional": float(d["price"]) * d["buy"], "trades": d["buy_n"]} for d in by_buy],
        "top_sell": [{"price": float(d["price"]), "sell_qty": d["sell"],
                      "notional": float(d["price"]) * d["sell"], "trades": d["sell_n"]} for d in by_sell],
    }
