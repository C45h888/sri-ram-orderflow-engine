"""Tape substrate — taker-tape aggregation and cross-venue flow math.

Owns the canonical ``summarize`` flow summary (the trade-tape half plus the
top-of-book metrics it reports), bucketed CVD, bucket correlation, turnover
share, and price-bucketed flow. ``microprice_skew_bps`` lives here because
``summarize`` computes it — substrates never import each other, so the helper
co-locates with its consumer.

Pure math over normalized trades (``ts``, ``price``, ``qty``,
``is_buyer_maker``) and books (``bids``/``asks`` as ``(price, qty)``).
"""

from __future__ import annotations

import math
import statistics
from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal, InvalidOperation, localcontext

from market_service.microstructure.microprice import queue_skew_bps
from market_service.microstructure.fitting_common import ARITHMETIC, paired_correlation
from market_service.microstructure.trade_flow import TradeTotals, price_totals


def _bucket(ts_ms: int, window_s: int) -> int:
    if window_s <= 0:
        raise ValueError("window_s must be positive")
    return (ts_ms // (window_s * 1000)) * window_s


def _weighted_price_stats(prices: list[float], qtys: list[float]) -> tuple[float | None, float | None]:
    """VWAP and volume-weighted population standard deviation for a nonempty tape."""
    weight = math.fsum(qtys)
    if not weight:
        return None, None
    # Work on offsets so a small tick is not lost by subtracting two
    # nearly equal squared prices. A constant tape then has exactly zero spread.
    origin = min(prices)
    offset = math.fsum((p - origin) * q for p, q in zip(prices, qtys)) / weight
    variance = math.fsum(
        ((p - origin) - offset) ** 2 * q for p, q in zip(prices, qtys)
    ) / weight
    return origin + offset, math.sqrt(variance)


def summarize(trades: list[dict], book: dict | None = None, depth_levels: int = 20) -> dict:
    """Return deterministic flow metrics plus the figures used to calculate them."""
    if depth_levels <= 0:
        raise ValueError("depth_levels must be positive")
    trades = list(trades)
    book = book or {}
    bids = [(float(p), float(q)) for p, q in book.get("bids", [])[:depth_levels]]
    asks = [(float(p), float(q)) for p, q in book.get("asks", [])[:depth_levels]]
    with localcontext(ARITHMETIC):
        bid_notional = sum((Decimal(str(p)) * Decimal(str(q)) for p, q in bids), Decimal(0))
        ask_notional = sum((Decimal(str(p)) * Decimal(str(q)) for p, q in asks), Decimal(0))
        depth_total = bid_notional + ask_notional
        obi = float((bid_notional - ask_notional) / depth_total) if depth_total else None
        spread = bps = None
        if bids and asks:
            bid, ask = Decimal(str(bids[0][0])), Decimal(str(asks[0][0]))
            spread = float(ask - bid)
            bps = float(20000 * (ask - bid) / (ask + bid)) if ask + bid else None
    book_metrics = {
        "best_bid": bids[0][0] if bids else None,
        "best_ask": asks[0][0] if asks else None,
        "spread": spread, "spread_bps": bps, "obi": obi,
        "micro_price_skew_bps": microprice_skew_bps(bids, asks),
        "book_levels": min(len(bids), len(asks)),
        "book_bid_notional": float(bid_notional),
        "book_ask_notional": float(ask_notional),
    }
    totals = TradeTotals()
    prices, quantities = [], []
    last_price = last_ts = None
    for trade in trades:
        price, qty = totals.add(trade)
        prices.append(float(price))
        quantities.append(qty)
        ts = int(trade["ts"])
        if last_ts is None or ts >= last_ts:
            last_ts, last_price = ts, float(price)

    with localcontext(ARITHMETIC):
        median = statistics.median(quantities) if quantities else None
        threshold = median * 5 if median else None
        ratio = float(totals.buy / totals.sell) if totals.sell else None
        large = [
            {"ts": int(t["ts"]), "price": float(t["price"]), "qty": float(qty),
             "notional_usd": float(Decimal(str(t["price"])) * qty),
             "side": "sell" if t["is_buyer_maker"] else "buy", "venue": t.get("venue", "unknown")}
            for t, qty in zip(trades, quantities) if threshold is not None and qty >= threshold
        ]
    vwap, vwap_stddev = _weighted_price_stats(prices, [float(q) for q in quantities])
    return {
        "trade_count": len(trades), "buy_vol": float(totals.buy), "sell_vol": float(totals.sell),
        "buy_notional_usd": float(totals.buy_quote), "sell_notional_usd": float(totals.sell_quote),
        "cvd": totals.net, "cvd_usd": totals.net_quote,
        "buy_share": totals.buy_share, "buy_sell_ratio": ratio,
        "vwap": vwap, "vwap_stddev": vwap_stddev,
        "last_price": last_price, "last_ts": last_ts,
        "large_trades": large[:10], "large_trade_count": len(large),
        "large_trade_kept": min(len(large), 10), **book_metrics,
    }


def bucketed_cvd(trades: Iterable[dict], window_s: int = 60) -> list[dict]:
    buckets: dict[int, TradeTotals] = defaultdict(TradeTotals)
    for trade in trades:
        buckets[_bucket(int(trade["ts"]), window_s)].add(trade)
    return [{
        "t": ts, "delta": value.net, "delta_usd": value.net_quote,
        "buy": float(value.buy), "sell": float(value.sell),
        "buy_usd": float(value.buy_quote), "sell_usd": float(value.sell_quote),
        "trades": value.buy_n + value.sell_n,
    } for ts, value in sorted(buckets.items())]


def correlate(a: list[float], b: list[float]) -> float | None:
    return paired_correlation(a, b)


def cvd_series_corr(spot_buckets: list[dict], fut_buckets: list[dict], window_s: int = 60) -> dict:
    spot = {b["t"]: b["delta"] for b in spot_buckets}
    futures = {b["t"]: b["delta"] for b in fut_buckets}
    common = sorted(set(spot) & set(futures))
    return {
        "aligned_buckets": len(common),
        "spot_vs_futures_corr": correlate([spot[t] for t in common], [futures[t] for t in common]),
        "aligned": [{"t": t, "spot_delta": spot[t], "futures_delta": futures[t]} for t in common],
        "spot_buckets": spot_buckets, "fut_buckets": fut_buckets,
        "window_seconds": window_s,
    }


def microprice_skew_bps(bids: Iterable, asks: Iterable) -> float | None:
    """Top-of-book microprice vs simple mid, in basis points.

    microprice = size-weighted mid of the best bid/ask. A positive skew means
    the size-weighted price sits above the simple mid (aggressive sellers being
    absorbed), negative means the reverse. Returns None when the book is empty.

    Legacy source: continue_monitor.micro_skew_bps.
    ``bids``/``asks`` are iterables of ``(price, qty)`` pairs.
    """
    bid, ask = next(iter(bids), None), next(iter(asks), None)
    if bid is None or ask is None:
        return None
    try:
        value = queue_skew_bps(Decimal(str(bid[0])), Decimal(str(bid[1])),
                               Decimal(str(ask[0])), Decimal(str(ask[1])))
    except (InvalidOperation, IndexError, TypeError, ValueError):
        return None
    return float(value) if value is not None else None


def spot_turnover_share(spot_notional_usd: float | None, futures_notional_usd: float | None) -> float | None:
    """Spot's share of combined spot+futures turnover (0..1).

    A cross-venue activity-split: how much of the tradable flow is happening on
    spot vs the perpetual. High spot share = real-money venue leading; low = the
    perp (leveraged) is dominating. Returns None if either leg is missing.

    Legacy source: continue_monitor.spot_pct_of_turnover.
    """
    if spot_notional_usd is None or futures_notional_usd is None:
        return None
    grand = float(spot_notional_usd) + float(futures_notional_usd)
    if grand <= 0:
        return None
    return float(spot_notional_usd) / grand


def price_bucketed_flow(
    trades: Iterable[dict],
    bucket_size: float = 0.05,
    window_s: int = 300,
    now_ts: int | None = None,
) -> list[dict]:
    """PRICE-bucketed buy/sell flow (vs the time-bucketed `bucketed_cvd`).

    Buckets trades by price rounded to the nearest ``bucket_size`` and sums
    buy/sell qty, net, and trade count per price level. This exposes level-by-
    level absorption (which price steps are being defended/broken), used by the
    keystone framework. With an explicit ``now_ts``, only trades within the
    trailing ``window_s``, inclusive of both endpoints, are kept.

    Legacy source: spot_fut_assess.bucket_flow / flow5m price-bucket logic.

    Returns a list of ``{"price", "buy", "sell", "net", "trades"}`` sorted by price.
    """
    if window_s <= 0:
        raise ValueError("window_s must be positive")
    if bucket_size <= 0:
        raise ValueError("bucket_size must be positive")
    if now_ts is not None:
        cutoff = now_ts - window_s * 1000
        trades = (t for t in trades if cutoff <= int(t["ts"]) <= now_ts)
    return [{
        "price": price, "buy": float(value.buy), "sell": float(value.sell),
        "net": value.net, "trades": value.buy_n + value.sell_n,
    } for price, value in sorted(price_totals(trades, bucket_size).items())]
