"""Freeze a falsifiable midpoint-touch question, not a probability of a trade.

Inputs end at the anchor. Later quotes are *only* for target_replay. Historical
paths use the same relative barriers and disjoint, already completed horizons.
The named rule is an exploratory challenger to the two replay baselines; a
matching past path is not a calibration sample or a validated price forecast.
"""
from __future__ import annotations

from bisect import bisect_right
from decimal import Decimal, localcontext
import hashlib
import json
from typing import Any

from market_service.runtime.horizons import LONG_HORIZONS_MS

from .contracts import OrderBookEvent
from .microprice import mid
from .fitting_common import ARITHMETIC
from .target_replay import MAX_EVENT_GAP_MS, advancing_transition, score_target

TARGET_RULE_VERSION = "mid-touch-flow-v2"
FLOW_WINDOW_MS = 60_000
MIN_PRIOR_PATHS = 4


def positive_price(value: Any) -> Decimal:
    """Bound precision and magnitude before formatting operator input."""
    try:
        price = Decimal(str(value))
        if (price.is_finite() and price > 0 and -18 <= price.adjusted() <= 18
                and len(price.as_tuple().digits) <= 28):
            return price
    except (ArithmeticError, ValueError, TypeError):
        pass
    raise ValueError("expected a finite positive price with at most 28 significant digits")


def _prior_paths(question, events, stamps, spans):
    """Walk backwards in horizon-sized steps, never reusing a future label.

    Only the final coverage quote can be after an expiry; the scorer cannot
    count it as a touch. No interpolation between recorded midpoints.
    """
    horizon_ms = LONG_HORIZONS_MS[question["horizon"]]
    reference = Decimal(question["reference_price"])
    counts = {"touch": 0, "no_touch": 0, "excluded": 0}
    end = len(events) - 1
    while end > 0:
        start = bisect_right(stamps, stamps[end] - horizon_ms, 0, end) - 1
        if start < 0:
            break
        base = mid(events[start].current)
        prior = {**question, "reference_price": str(base), "as_of_ms": stamps[start],
                 "expires_at_ms": stamps[start] + horizon_ms}
        for key in ("target_price", "invalidation_price"):
            if question[key] is not None:
                prior[key] = str(Decimal(question[key]) * base / reference)
        row = score_target(prior, events[start:end + 1], degraded_spans=spans)
        counts[row.get("actual") or "excluded"] += 1
        end = start
    return counts


def build_target_hypothesis(
    events: list[OrderBookEvent], *, symbol: str, venue: str,
    target_price: Any, horizon: str, invalidation_price: Any = None,
    degraded_spans: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Bind one target and optional opposite barrier to an ordered snapshot."""
    with localcontext(ARITHMETIC):
        return _build_target_hypothesis(
            events, symbol=symbol, venue=venue, target_price=target_price, horizon=horizon,
            invalidation_price=invalidation_price, degraded_spans=degraded_spans,
        )


def _build_target_hypothesis(
    events: list[OrderBookEvent], *, symbol: str, venue: str,
    target_price: Any, horizon: str, invalidation_price: Any = None,
    degraded_spans: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if horizon not in LONG_HORIZONS_MS:
        raise ValueError("target horizon must be 15m, 1h or 4h")
    if not events:
        raise ValueError("no_intervals: no captured quote for target")
    stamps = [e.current.exchange_ts_ms for e in events]
    if any(a > b for a, b in zip(stamps, stamps[1:])):
        raise ValueError("target tape must be in exchange order")
    if any((e.current.symbol, e.current.venue) != (symbol.upper(), venue) for e in events):
        raise ValueError("target tape identity mismatch")
    last = events[-1]
    quote = last.current
    quote.validate()
    if last.source_quality != "exact_feed" or quote.bid_qty <= 0 or quote.ask_qty <= 0:
        raise ValueError("no usable latest quote")
    stamp = stamps[-1]
    base = mid(quote)
    target = positive_price(target_price)
    stop = positive_price(invalidation_price) if invalidation_price is not None else None
    if target == base:
        raise ValueError("target_eq_current: target already at reference midpoint")
    sign = 1 if target > base else -1
    if stop is not None and (stop - base) * sign >= 0:
        raise ValueError("invalidation must be on the opposite side of the reference midpoint")
    target_text = format(target.normalize(), "f")
    stop_text = format(stop.normalize(), "f") if stop is not None else None
    question = {
        "version": TARGET_RULE_VERSION, "symbol": symbol.upper(), "venue": venue,
        "as_of_ms": stamp, "expires_at_ms": stamp + LONG_HORIZONS_MS[horizon],
        "anchor_update_id": quote.update_id, "price_source": "microstructure_mid",
        "reference_price": str(base), "target_price": target_text,
        "invalidation_price": stop_text,
        "horizon": horizon, "direction": "up" if sign > 0 else "down",
    }
    digest = hashlib.sha256(json.dumps(question, sort_keys=True).encode()).hexdigest()
    question.update(hypothesis_id=f"target-{digest[:24]}", prediction="abstain",
                    validation_status="unvalidated", ofi=None, supporting=[], opposing=[])
    spans = degraded_spans or []
    try:
        spans = [span for span in spans if isinstance(span, dict)]
        for span in spans:
            int(span["start_ts_ms"])
            int(span["end_ts_ms"])
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ValueError("invalid degraded spans for target hypothesis") from exc
    start = stamp - FLOW_WINDOW_MS
    anchor = bisect_right(stamps, start) - 1
    if anchor < 0:
        return {**question, "reason": "insufficient 60s flow history"}
    recent = events[anchor:]
    if (any(e.source_quality != "exact_feed" or not advancing_transition(e) for e in recent)
            or any(b - a >= MAX_EVENT_GAP_MS for a, b in zip(stamps[anchor:-1], stamps[anchor + 1:]))
            or any(s["start_ts_ms"] <= stamp and s["end_ts_ms"] > stamps[anchor]
                   and s.get("quality") != "exact_feed" for s in spans)):
        return {**question, "reason": "interrupted 60s flow history"}

    # The anchor quote is a price reference, not a transition in (start, t].
    ofi = sum((e.contribution for e in recent[1:]), Decimal(0))
    move = base - mid(recent[0].current)
    imbalance = (quote.bid_qty - quote.ask_qty) / (quote.bid_qty + quote.ask_qty)
    evidence = {"ofi": ofi, "mid_change": move, "queue_imbalance": imbalance}
    if not all(v.is_finite() for v in evidence.values()):
        raise ValueError("non-finite microstructure input")
    question.update({key: str(value) for key, value in evidence.items()})
    question.update(flow_window_ms=FLOW_WINDOW_MS, spread=str(quote.ask_price - quote.bid_price),
                    supporting=[k for k, v in evidence.items() if v * sign > 0],
                    opposing=[k for k, v in evidence.items() if v * sign < 0])
    paths = _prior_paths(question, events, stamps, spans)
    question["prior_paths"] = paths
    # A locked rule for shadow evaluation, not a conversion of OFI to odds.
    # These three related readings are NOT three independent confirmations.
    completed = paths["touch"] + paths["no_touch"]
    if completed < MIN_PRIOR_PATHS:
        question["reason"] = "insufficient completed comparable paths"
    elif len(question["supporting"]) == len(evidence) and paths["touch"] > paths["no_touch"]:
        question.update(prediction="touch", reason="flow and quote response align with prior path majority")
    elif len(question["opposing"]) == len(evidence) and paths["no_touch"] > paths["touch"]:
        question.update(prediction="no_touch", reason="flow and quote response oppose target; prior majority missed")
    else:
        question["reason"] = ("no completed comparable path" if not paths["touch"] + paths["no_touch"]
                              else "mixed or neutral evidence; no directional call")
    return question
