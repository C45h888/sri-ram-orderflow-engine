"""DELTA substrate — the signed -2..+2 DELTA variable.

Combo of range wall imbalance + taker buy/sell flow alignment, plus the
per-band imbalance heatmap. Lifted from legacy ``consolidated.py:107`` and
``delta_calc.py:96``. Pure over normalized inputs (book dict + taker_buy_sell
list); deterministic and bias-free.
"""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Iterable, Sequence
from decimal import Decimal, ROUND_FLOOR, localcontext
from typing import Any

from market_service.microstructure.fitting_common import ARITHMETIC
from market_service.microstructure.tick import band_edges


def _pairs(levels: Iterable[Sequence[float]] | None) -> list[tuple[float, float]]:
    """Coerce an iterable of (price, qty) sequences into a list of float pairs."""
    out: list[tuple[float, float]] = []
    for row in levels or ():
        if not isinstance(row, (list, tuple)) or len(row) < 2:
            continue
        try:
            out.append((float(row[0]), float(row[1])))
        except (TypeError, ValueError):
            continue
    return out


def wall_imbalance(levels: Iterable[Sequence[float]], lo: float, hi: float) -> float:
    """Unnormalized one-sided quantity in the closed price interval."""
    return math.fsum(q for p, q in _pairs(levels) if lo <= p <= hi)


def _band_quantities(levels: Iterable, edges: list[float]) -> list[float]:
    amounts = [Decimal(0)] * (len(edges) - 1)
    with localcontext(ARITHMETIC):
        for price, qty in _pairs(levels):
            index = bisect_right(edges, price) - 1
            if 0 <= index < len(amounts):
                amounts[index] += Decimal(str(qty))
    return [float(q) for q in amounts]


def _range_totals(grid: dict) -> tuple[float, float, float]:
    """Reduce live and WS bands identically, including an exactly balanced book."""
    with localcontext(ARITHMETIC):
        bid = sum(Decimal(str(b["bid_qty"])) for b in grid["bands"])
        ask = sum(Decimal(str(b["ask_qty"])) for b in grid["bands"])
        imbalance = float((bid - ask) / (bid + ask)) if bid + ask > 0 else 0.0
        return float(bid), float(ask), imbalance


def range_imbalance(
    book: dict[str, Any],
    price: float,
    half_range: float = 0.75,
    band_step: float = 0.10,
) -> dict[str, Any]:
    """Per-band wall imbalance across [price-half_range, price+half_range].

    Returns one entry per ``band_step`` slice plus the summed range imbalance
    (sum of per-band signed imbalances, each in -1..+1). Bands with no qty
    contribute 0. The band grid lives here so callers don't have to compute
    the geometric banding themselves.
    """
    if any(isinstance(v, bool) or not math.isfinite(v) for v in (price, half_range, band_step)):
        raise ValueError("price, half_range and band_step must be finite numbers")
    if half_range <= 0 or band_step <= 0:
        raise ValueError("half_range and band_step must be positive")
    # Include the buckets containing both endpoints of the requested range.
    # Each level, including an exact edge, belongs to at most one bucket.
    with localcontext(ARITHMETIC):
        center, half, step = (Decimal(str(v)) for v in (price, half_range, band_step))
        first = ((center - half) / step).to_integral_value(rounding=ROUND_FLOOR)
        edges = band_edges(first * step, center + half, step)
    lo, hi = edges[0], edges[-1]
    bids = _band_quantities(book.get("bids") or (), edges)
    asks = _band_quantities(book.get("asks") or (), edges)
    bands = []
    for i, (bq, aq) in enumerate(zip(bids, asks)):
        total = bq + aq
        bands.append({
            "lo": edges[i], "hi": edges[i + 1], "bid_qty": bq, "ask_qty": aq,
            "imbalance": (bq - aq) / total if total > 0 else 0.0,
        })
    sum_imb = math.fsum(row["imbalance"] for row in bands)

    return {
        "price": price,
        "range": {"lo": lo, "hi": hi, "half": half_range, "step": band_step},
        "bands": bands,
        "sum_imbalance": sum_imb,
    }


def flow_alignment(taker_buy_sell: list[dict[str, Any]] | None) -> float:
    """Latest-bar taker buy alignment, normalized to -1..+1.

    ``taker_buy_sell`` is a list of bars newest-last (Binance default). Uses
    the last bar's buySellRatio if present, else falls back to the buy_vol /
    (buy_vol + sell_vol) ratio. Returns 0 on missing / empty / malformed input.
    """
    if not taker_buy_sell:
        return 0.0
    last = taker_buy_sell[-1] if isinstance(taker_buy_sell[-1], dict) else None
    if not last:
        return 0.0
    # Prefer buySellRatio (buy_vol / sell_vol) — Binance's canonical field.
    for k in ("buySellRatio", "buy_sell_ratio"):
        if k in last and last[k] is not None:
            try:
                r = float(last[k])
                # buySellRatio = 1 means neutral; >1 = buy-heavy, <1 = sell-heavy.
                # Map (0, +inf) onto (-1, +1) via tanh-like transform so a
                # 2:1 buy ratio doesn't pin to +1.
                if r <= 0:
                    return -1.0
                # r -> (r - 1) / (r + 1) gives (-1, +1) for r in (0, +inf)
                return (r - 1.0) / (r + 1.0)
            except (TypeError, ValueError):
                pass
    bv = float(last.get("buyVol") or last.get("buy_vol") or 0)
    sv = float(last.get("sellVol") or last.get("sell_vol") or 0)
    s = bv + sv
    if s <= 0:
        return 0.0
    return (bv / s - 0.5) * 2  # -1..+1


def tbr_last_pct(taker_buy_sell: list[dict[str, Any]] | None) -> float | None:
    """Latest-bar taker buy share as a percentage (50 = neutral). None on missing."""
    if not taker_buy_sell:
        return None
    last = taker_buy_sell[-1] if isinstance(taker_buy_sell[-1], dict) else None
    if not last:
        return None
    bv = float(last.get("buyVol") or last.get("buy_vol") or 0)
    sv = float(last.get("sellVol") or last.get("sell_vol") or 0)
    s = bv + sv
    if s <= 0:
        return None
    return bv / s * 100.0


def tbr_avg_pct(taker_buy_sell: list[dict[str, Any]] | None, last_n: int = 3) -> float | None:
    """Average taker buy share over the last ``last_n`` bars (3 by default)."""
    if not taker_buy_sell:
        return None
    rows = taker_buy_sell[-last_n:] if last_n > 0 else []
    if not rows:
        return None
    bv_total = sv_total = 0.0
    for r in rows:
        if not isinstance(r, dict):
            continue
        bv_total += float(r.get("buyVol") or r.get("buy_vol") or 0)
        sv_total += float(r.get("sellVol") or r.get("sell_vol") or 0)
    s = bv_total + sv_total
    if s <= 0:
        return None
    return bv_total / s * 100.0


def delta_variable(
    book: dict[str, Any],
    taker_buy_sell: list[dict[str, Any]] | None,
    price: float,
    *,
    half_range: float = 0.75,
    band_step: float = 0.10,
) -> dict[str, Any]:
    """DELTA = range wall imbalance + flow alignment. Range: -2..+2.

    Legacy source: ``consolidated.py:107``, ``delta_calc.py:96``. Returns the
    band grid alongside the signed combo so callers can read both the
    heatmap (per-band bid/ask imbalance) and the single signed variable.

    ``wall_imbalance`` matches the legacy single-value form:
        (sum_bids - sum_asks) / (sum_bids + sum_asks) over the half-range
    — a number in -1..+1. ``flow_alignment`` is also -1..+1 (from the latest
    taker buy/sell bar). The DELTA sum is the legacy -2..+2 contract.

    ``bands`` and ``sum_imbalance`` are the per-band heatmap (each in -1..+1,
    sum lives in -N..+N where N=number of bands). The per-band sum is exposed
    as ``delta_raw`` for callers who want the unbounded version.
    """
    grid = range_imbalance(book, price, half_range=half_range, band_step=band_step)
    fa = flow_alignment(taker_buy_sell)

    sum_b, sum_a, wall_imb = _range_totals(grid)

    delta = wall_imb + fa  # -2..+2
    raw = grid["sum_imbalance"] + fa
    n_bands = max(len(grid["bands"]), 1)
    tbr_pct = tbr_last_pct(taker_buy_sell)
    return {
        "price": price,
        "wall_imbalance": wall_imb,             # -1..+1 (legacy single-value)
        "flow_alignment": fa,                   # -1..+1
        "delta": delta,                          # -2..+2 (legacy contract)
        "delta_raw": raw,                        # sum-of-bands + fa, unbounded
        "tbr_last_pct": tbr_pct,                 # 0..100, None on missing
        "tbr_3avg_pct": tbr_avg_pct(taker_buy_sell, 3),
        "bands": grid["bands"],
        "range": grid["range"],
        "n_bands": n_bands,
        "range_totals": {"bid_qty": sum_b, "ask_qty": sum_a},
    }


def delta_state(delta: float) -> str:
    """Map a signed DELTA value to a human-readable state label."""
    if delta > 1.0:
        return "BUYERS_IN_CONTROL"
    if delta > 0.25:
        return "BUYERS_FAVORED"
    if delta > 0.0:
        return "BUYERS_SLIGHTLY_FAVORED"
    if delta > -0.25:
        return "SELLERS_SLIGHTLY_FAVORED"
    if delta > -1.0:
        return "SELLERS_FAVORED"
    return "SELLERS_IN_CONTROL"


def multi_timeframe_delta(
    book: dict[str, Any],
    taker_buy_sell: list[dict[str, Any]] | None,
    price: float,
    *,
    ws_deltas: list[dict[str, Any]] | None = None,
    now_ms: int | None = None,
    horizons_min: Sequence[int] = (5, 15, 240),
    half_range: float = 0.75,
    band_step: float = 0.10,
) -> dict[str, Any]:
    """Combine live flow with the newest eligible WS slice in each horizon.

    If no slice falls within [cutoff, now_ms], retain the live single-book
    diagnostic with deltas_in_window=0. Horizons can select the same slice.
    WS evidence requires an explicit as-of clock. A live-only calculation
    without that clock carries a null now_ms.
    """
    if (ws_deltas or now_ms is not None) and (type(now_ms) is not int or now_ms < 0):
        raise ValueError("WS windows require an explicit nonnegative now_ms")
    live = delta_variable(
        book, taker_buy_sell, price,
        half_range=half_range, band_step=band_step,
    )
    fa = live["flow_alignment"]
    live_state = delta_state(live["delta"])

    # Preserve the existing latest-slice diagnostic. A stored WS slice
    # alone is not evidence of cumulative book depth or horizon movement.
    deltas: dict[int, dict[str, Any]] = {}
    ws = [row for row in ws_deltas or ()
          if isinstance(row, dict) and type(row.get("exchange_ts_ms")) is int
          and 0 < row["exchange_ts_ms"] <= now_ms
          and (row.get("received_ts_ms") is None
               or (type(row["received_ts_ms"]) is int and 0 < row["received_ts_ms"] <= now_ms))]
    if ws:
        newest = max(ws, key=lambda row: (row["exchange_ts_ms"], row.get("received_ts_ms") or 0))
        grid = range_imbalance(newest, price, half_range=half_range, band_step=band_step)
        _, _, imbalance = _range_totals(grid)
        for h in horizons_min:
            cutoff = now_ms - h * 60 * 1000
            if newest["exchange_ts_ms"] < cutoff:
                continue
            d = imbalance + fa
            deltas[h] = {
                "delta": round(d, 4),
                "wall_imbalance": round(imbalance, 4),
                "flow_alignment": round(fa, 4),
                "window_min": h,
                "deltas_in_window": sum(row["exchange_ts_ms"] >= cutoff for row in ws),
                "state": delta_state(d),
            }
    # Fallback: any horizon without a WS window uses the live single delta.
    for h in horizons_min:
        if h not in deltas:
            deltas[h] = {
                "delta": round(live["delta"], 4),
                "wall_imbalance": round(live["wall_imbalance"], 4),
                "flow_alignment": round(fa, 4),
                "window_min": h,
                "deltas_in_window": 0,
                "state": live_state,
            }

    return {
        **live,
        "state": live_state,
        "deltas": deltas,
        "now_ms": now_ms,
    }
