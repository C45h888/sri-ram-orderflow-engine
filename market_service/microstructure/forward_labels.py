"""Join same-tape vectors and quotes by exchange time and occurrence.

Replay preserves tape order within a timestamp. The typed evaluator has
explicit event IDs and its own bounded observation-delay policy.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from decimal import Decimal, localcontext
from typing import Any

from market_service.runtime.horizons import NATIVE_HORIZON_ORDER

from .contracts import FeatureVector, ForwardObservation
from .fitting_common import ARITHMETIC


def _span_reason(spans: list[dict[str, Any]] | None, start: int, endpoint: int) -> str | None:
    """Keep the legacy half-open path through the actual resolving timestamp."""
    for span in spans or ():
        try:
            lo, hi = int(span["start_ts_ms"]), int(span["end_ts_ms"])
            quality = str(span.get("quality") or "")
            if hi < lo:
                return "invalid_quality_span"
            if quality != "exact_feed" and lo < endpoint and hi > start:
                return str(span.get("reason") or quality or "invalid_quality")
        except (KeyError, TypeError, ValueError, OverflowError):
            return "invalid_quality_span"
    return None


def build_forward_observations(
    vectors: list[FeatureVector],
    mids: list[tuple[int, Decimal]],
    *,
    tick_size: Decimal,
    venue: str,
    quality_spans: list[dict[str, Any]] | None = None,
) -> tuple[list[ForwardObservation], dict[str, int]]:
    """Resolve the first quote at or after each horizon against the vector's own mid.

    Both inputs must retain the same tape order within each millisecond. An
    unequal number of anchors and quotes at t leaves the origin unidentified.
    A missing, ambiguous or degraded label carries an exclusion and no endpoint.
    """
    if not isinstance(tick_size, Decimal):
        raise TypeError("tick_size must be Decimal")
    if not tick_size.is_finite() or tick_size <= 0:
        raise ValueError("tick_size must be finite and positive")
    series = sorted(mids, key=lambda row: row[0])
    stamps = [ts for ts, _ in series]
    counts = Counter(stamps)
    needed = Counter(v.ts_ms for v in vectors if v.venue == venue)
    used: Counter[int] = Counter()
    log = {"excluded_total": 0}
    out = []
    for vec in vectors:
        ts = vec.ts_ms
        anchor = bisect_left(stamps, ts)
        if vec.venue == venue:
            anchor += used[ts]
            used[ts] += 1
        ticks: dict[int, str | None] = {}
        quote: dict[int, str | None] = {}
        excluded: dict[int, str] = {}
        resolved: dict[int, int] = {}
        for h in NATIVE_HORIZON_ORDER:
            target = ts + h
            end = bisect_left(stamps, target)
            endpoint = stamps[end] if end < len(series) else target
            reason = ("venue_mismatch" if vec.venue != venue
                      else _span_reason(quality_spans, ts, endpoint))
            if not reason:
                if end == len(series):
                    reason = "end_of_window"
                elif not counts[ts]:
                    reason = "missing_anchor_quote"
                elif needed[ts] != counts[ts]:
                    reason = "ambiguous_anchor_quote"
            if reason:
                ticks[h], quote[h], excluded[h] = None, None, reason
                log[f"excluded_{h}"] = log.get(f"excluded_{h}", 0) + 1
                log["excluded_total"] += 1
                continue
            with localcontext(ARITHMETIC):
                change = series[end][1] - series[anchor][1]
                quote[h], ticks[h] = format(change, "f"), format(change / tick_size, "f")
            resolved[h] = endpoint
        out.append(ForwardObservation(x=vec, y_ticks=ticks, y_quote=quote,
                                      price_source="microstructure_mid", excluded=excluded,
                                      resolved_target_ts_ms=resolved))
    return out, log
