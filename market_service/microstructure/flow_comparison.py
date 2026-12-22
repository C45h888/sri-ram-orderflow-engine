"""Descriptive continuation versus absorption on a frozen best-quote tape.

This is not a trade classifier or a significance test. OFI includes quote
moves, additions and cancellations; the tape cannot identify executions or
who replenished a queue. Compare mutually exclusive quote-response patterns
following predeclared signed impulses, not fitted returns or probabilities.
"""
from __future__ import annotations

from bisect import bisect_right
from decimal import Decimal

from market_service.runtime.horizons import NATIVE_HORIZON_ORDER

from .contracts import OrderBookEvent
from .tick import resolve_tick_size

COMPARISON_VERSION = "signed-quote-response-v2"
_MIN_DEPTH_FRACTION = Decimal("0.5")
_MIN_REPLENISHMENTS = 2
_MIN_ELIGIBLE = 5


def _degraded_spans(spans: list[dict] | None) -> list[tuple[int, int]]:
    """Validate legacy caller spans before they can censor a response window."""
    if spans is None:
        return []
    if not isinstance(spans, (list, tuple)):
        raise ValueError("invalid degraded spans")
    validated = []
    for span in spans:
        if not isinstance(span, dict):
            raise ValueError("invalid degraded spans")
        start, end = span.get("start_ts_ms"), span.get("end_ts_ms")
        quality = span.get("quality")
        if (type(start) is not int or type(end) is not int or start < 0 or end < start
                or quality is not None and type(quality) is not str):
            raise ValueError("invalid degraded spans")
        if quality != "exact_feed" and start < end:
            validated.append((start, end))
    return sorted(validated)


def compare_flow_responses(
    events: list[OrderBookEvent], *, horizon_ms: int,
    degraded_spans: list[dict] | None = None,
    tick_size: Decimal | None = None,
) -> dict:
    """Scan non-overlapping windows anchored on large signed OFI updates.

    The anchor exceeds half of pre-update mean best depth. Measure response
    from the *post*-update quote, so the anchor's own repricing isn't counted
    as continuation. Use the last quote at or before the horizon and require
    tape coverage through the horizon; never cross a degraded span. Frozen
    replay can supply its recorded tick; legacy callers use the registry.
    """
    result = {"version": COMPARISON_VERSION, "status": "not_tested",
              "horizon_ms": horizon_ms}
    if horizon_ms not in NATIVE_HORIZON_ORDER:
        return {**result, "reason": "quote-response comparison requires a native horizon"}
    if not events:
        return {**result, "reason": "no replayed quote events"}
    try:
        spans = _degraded_spans(degraded_spans)
    except ValueError:
        return {**result, "reason": "invalid_degraded_spans"}

    stamps = [event.current.exchange_ts_ms for event in events]
    first = events[0].current
    tick = resolve_tick_size(first.symbol, first.venue) if tick_size is None else tick_size
    if not isinstance(tick, Decimal) or not tick.is_finite() or tick <= 0:
        raise ValueError("tick size must be a finite positive Decimal")
    counts = dict(eligible_impulses=0, continuation_like=0, absorption_like=0,
                  mixed_or_neither=0, excluded_impulses=0)
    i = span_index = 0
    while i < len(events):
        anchor = events[i]
        pre = anchor.previous
        depth = (pre.bid_qty + pre.ask_qty) / 2
        if depth <= 0 or not anchor.contribution or abs(anchor.contribution) < depth * _MIN_DEPTH_FRACTION:
            i += 1
            continue
        t = stamps[i]
        end = t + horizon_ms
        j = bisect_right(stamps, end, lo=i + 1)
        # Never select overlapping response windows, even if the chosen
        # candidate later fails the tape-quality check.
        after_anchor = events[i + 1:j]
        i = j
        while span_index < len(spans) and spans[span_index][1] <= t:
            span_index += 1
        crossed_gap = span_index < len(spans) and spans[span_index][0] <= end
        if (not after_anchor or stamps[-1] < end or crossed_gap
                or anchor.source_quality != "exact_feed"
                or any(event.source_quality != "exact_feed" for event in after_anchor)):
            counts["excluded_impulses"] += 1
            continue
        counts["eligible_impulses"] += 1
        start, stop = anchor.current, after_anchor[-1].current
        positive = anchor.contribution > 0
        price, size = ("ask_price", "ask_qty") if positive else ("bid_price", "bid_qty")
        start_px, stop_px = getattr(start, price), getattr(stop, price)
        sign = 1 if positive else -1
        mid_response = sign * ((stop.bid_price + stop.ask_price) - (start.bid_price + start.ask_price)) / 2
        replenishments = sum(
            getattr(event.current, price) == getattr(event.previous, price) == start_px
            and getattr(event.current, size) > getattr(event.previous, size)
            for event in after_anchor
        )
        if mid_response > tick and sign * (stop_px - start_px) > 0:
            counts["continuation_like"] += 1
        elif abs(mid_response) <= tick and stop_px == start_px and replenishments >= _MIN_REPLENISHMENTS:
            counts["absorption_like"] += 1
        else:
            counts["mixed_or_neither"] += 1
    result.update(counts)
    if counts["eligible_impulses"] < _MIN_ELIGIBLE:
        result["reason"] = "fewer than five non-overlapping exact-tape impulses; no comparative conclusion"
    else:
        result.update(status="observed", reason="descriptive quote patterns only; not a causal or significance test")
    return result
