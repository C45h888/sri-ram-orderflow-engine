"""Large-print substrate — taker-tape classifiers for big prints.

tiered_large_flow (large/huge/whale notional aggregation over trailing
windows) and seller_aggression_classify (seller-aggression from big prints).
These classify the TAPE by print size — the tape classifiers split out of the
legacy ``technical`` module so time-series math (EMA/ATR/trend) and tape
classification live in separate substrates.

Pure math over normalized trades (``ts``, ``qty``, ``price``,
``is_buyer_maker``); deterministic and bias-free.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from decimal import Decimal, localcontext
from typing import Any

from market_service.microstructure.fitting_common import ARITHMETIC

_TIERS_DEFAULT = (("large", 50.0), ("huge", 200.0), ("whale", 500.0))


def _anchored_tape(
    trades: Iterable[dict], now_ms: int | None,
) -> tuple[Sequence[dict], int]:
    """Retain one-shot iterators for timestamp discovery and repeated window scans."""
    rows = trades if isinstance(trades, Sequence) else tuple(trades)
    if now_ms is None:
        now_ms = max((int(t["ts"]) for t in rows), default=0)
    return rows, now_ms


def tiered_large_flow(
    trades: Iterable[dict],
    now_ms: int | None = None,
    windows_min: Sequence[int] = (5, 15, 240),
    tiers: Sequence[tuple[str, float]] = _TIERS_DEFAULT,
) -> dict[str, dict]:
    """Aggregate taker notional by tier (large/huge/whale) over trailing windows.

    Filter-centered: trades are first FILTERED by tier size (large >= 50,
    huge >= 200, whale >= 500) then aggregated by notional + count over each
    trailing window (5m / 15m / 4h). ``trades`` are normalized dicts with
    ``ts``, ``qty``, ``price``, ``is_buyer_maker``. Windows include both
    endpoints. USD totals round once per window. The sell/buy notional
    ratio is undefined when there is no buy notional.
    """
    trades, now_ms = _anchored_tape(trades, now_ms)
    with localcontext(ARITHMETIC):
        return _tier_totals(trades, now_ms, windows_min, tiers)


def _tier_totals(
    trades: Sequence[dict], now_ms: int, windows_min: Sequence[int],
    tiers: Sequence[tuple[str, float]],
) -> dict[str, dict]:
    minute_ms = 60_000
    max_age = max(windows_min, default=0) * minute_ms
    per_min: dict[int, dict] = defaultdict(lambda: defaultdict(int))
    for t in trades:
        age = now_ms - int(t["ts"])
        if not 0 <= age <= max_age:
            continue
        # Group by the smallest whole-minute lookback that includes this
        # print, so even an anchor partway through a minute is exact.
        bucket = per_min[(age + minute_ms - 1) // minute_ms]
        qty = float(t["qty"])
        notional = Decimal(str(t["qty"])) * Decimal(str(t["price"]))
        side = "sell" if t.get("is_buyer_maker") else "buy"
        bucket[side] += notional
        for name, threshold in tiers:
            if qty >= threshold:
                bucket[f"{name}_{side}_usd"] += notional
                bucket[f"{name}_{side}_n"] += 1

    def _aggregate(window_min: int) -> dict:
        acc: dict = {"window_min": window_min}
        parts = [d for age_min, d in per_min.items() if age_min <= window_min]
        if parts:
            for name, _ in tiers:
                for side in ("buy", "sell"):
                    key_usd = f"{name}_{side}_usd"
                    key_n = f"{name}_{side}_n"
                    acc[key_usd] = float(round(sum(d.get(key_usd, 0) for d in parts)))
                    acc[key_n] = sum(d.get(key_n, 0) for d in parts)
        total_buy = sum(d.get("buy", 0) for d in parts)
        total_sell = sum(d.get("sell", 0) for d in parts)
        acc["sell_to_buy_ratio"] = float(round(total_sell / total_buy, 3)) if total_buy else None
        return acc

    return {f"flow_{w}min": _aggregate(w) for w in windows_min}


def seller_aggression_classify(
    trades: Iterable[dict],
    now_ms: int | None = None,
    window_min: int = 5,
    min_print_qty: float = 100.0,
) -> dict[str, Any]:
    """Seller aggression classification from large taker prints.

    Counts prints with ``qty >= min_print_qty`` inside the trailing
    ``window_min`` window, split by taker side (``is_buyer_maker`` True =
    taker sell). ``sell_ratio`` = taker-sell qty / taker-buy qty; the
    classification thresholds are the legacy seller_wall_check.py:233-240
    discriminator:

      sell_ratio > 1.5  → HIGH
      sell_ratio > 0.8  → MEDIUM
      otherwise         → LOW

    Null discipline: with no trades inside the window, ``sell_ratio`` and
    ``classification`` are None (no evidence — not a fabricated LOW). When
    big sells exist but big buys are zero the ratio is None (unbounded) and
    the classification is HIGH.

    ``trades`` are normalized dicts with ``ts``, ``qty``,
    ``is_buyer_maker``. Legacy source: seller_wall_check.py:162-240.
    """
    trades, now_ms = _anchored_tape(trades, now_ms)
    cutoff_ms = now_ms - window_min * 60 * 1000

    big_buys = 0
    big_sells = 0
    qty_buy = 0.0
    qty_sell = 0.0
    trades_in_window = 0
    for t in trades:
        try:
            ts = int(t["ts"])
            qty = float(t["qty"])
        except (TypeError, ValueError, KeyError):
            continue
        if not cutoff_ms <= ts <= now_ms:
            continue
        trades_in_window += 1
        if qty >= min_print_qty:
            if t.get("is_buyer_maker"):
                big_sells += 1
                qty_sell += qty
            else:
                big_buys += 1
                qty_buy += qty

    if trades_in_window == 0:
        return {
            "window_min": window_min,
            "min_print_qty": min_print_qty,
            "trades_in_window": 0,
            "big_buys": 0,
            "big_sells": 0,
            "taker_buy_qty": 0.0,
            "taker_sell_qty": 0.0,
            "sell_ratio": None,
            "classification": None,
        }

    if qty_buy > 0:
        sell_ratio: float | None = qty_sell / qty_buy
    else:
        sell_ratio = None

    if sell_ratio is None:
        classification = "HIGH" if qty_sell > 0 else None
    elif sell_ratio > 1.5:
        classification = "HIGH"
    elif sell_ratio > 0.8:
        classification = "MEDIUM"
    else:
        classification = "LOW"

    return {
        "window_min": window_min,
        "min_print_qty": min_print_qty,
        "trades_in_window": trades_in_window,
        "big_buys": big_buys,
        "big_sells": big_sells,
        "taker_buy_qty": qty_buy,
        "taker_sell_qty": qty_sell,
        "sell_ratio": sell_ratio,
        "classification": classification,
    }


def multi_window_aggression(
    trades: Iterable[dict],
    now_ms: int | None = None,
    windows_min: Sequence[int] = (5, 15, 240),
    min_print_qty: float = 100.0,
) -> dict[str, Any]:
    """Filter-centered seller-aggression across 5m / 15m / 4h windows.

    Each window filters the tape to big prints (``>= min_print_qty``) and
    classifies HIGH/MEDIUM/LOW per the legacy discriminator. Multi-timeframe
    companion to ``seller_aggression_classify`` so the large_print worker
    can report aggression regime per horizon, not only the single 5m view.
    """
    trades, now_ms = _anchored_tape(trades, now_ms)
    out: dict[str, Any] = {}
    for w in windows_min:
        out[w] = seller_aggression_classify(
            trades, now_ms=now_ms, window_min=w, min_print_qty=min_print_qty,
        )
    return out
