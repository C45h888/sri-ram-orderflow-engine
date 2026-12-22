"""Freeze an exploratory midpoint target; outcome scoring is operator-side."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, ClassVar

from market_service.microstructure.microprice import mid
from market_service.microstructure.target_hypothesis import (
    MIN_PRIOR_PATHS, TARGET_RULE_VERSION, build_target_hypothesis,
)
from market_service.runtime.horizons import LONG_HORIZONS_MS

from .contracts import ScopedRequest, choice, decimal_text, integer, price, request_fields
from .operation import Operation, RunContext, refused

_DEFAULT_LOOKBACKS = {"15m": 120, "1h": 360, "4h": 1080}
_REASONS = {
    "insufficient 60s flow history": "insufficient_recent_flow",
    "interrupted 60s flow history": "interrupted_recent_flow",
    "insufficient completed comparable paths": "insufficient_comparable_paths",
    "mixed or neutral evidence; no directional call": "mixed_or_neutral_evidence",
    "flow and quote response align with prior path majority": "flow_path_alignment",
    "flow and quote response oppose target; prior majority missed": "flow_path_opposition",
}


@dataclass(frozen=True, slots=True)
class MidpointRequest(ScopedRequest):
    operation: ClassVar[str] = "midpoint_target"

    target_price: Decimal
    horizon: str
    invalidation_price: Decimal | None
    lookback_minutes: int


def _parse(body: dict[str, Any]) -> MidpointRequest:
    scope = request_fields(
        body, required=("target_price", "horizon"),
        optional=("invalidation_price", "lookback_minutes"),
    )
    horizon = choice(body, "horizon", LONG_HORIZONS_MS)
    invalidation = body.get("invalidation_price")
    return MidpointRequest(
        scope, price(body["target_price"], "target_price"), horizon,
        price(invalidation, "invalidation_price") if invalidation is not None else None,
        integer(body, "lookback_minutes", default=_DEFAULT_LOOKBACKS[horizon],
                minimum=1, maximum=1440),
    )


def _run(request: MidpointRequest, ctx: RunContext) -> dict[str, Any]:
    quote = ctx.anchor.current
    if quote.bid_qty <= 0 or quote.ask_qty <= 0:
        raise refused("anchor_not_usable", detail="positive_best_quote_quantities_required")
    reference = mid(quote)
    if request.target_price == reference:
        raise refused("target_eq_current", reference_mid=decimal_text(reference))
    stop = request.invalidation_price
    if stop is not None and not (
        stop < reference < request.target_price or request.target_price < reference < stop
    ):
        raise refused("invalid_barrier_side", reference_mid=decimal_text(reference))

    lookback_ms = request.lookback_minutes * 60_000
    events = ctx.window(lookback_ms)
    ctx.coverage["target_history"] = {
        "requested_start_ms": ctx.as_of_ms - lookback_ms,
        "first_event_ms": events[0].current.exchange_ts_ms,
        "event_count": len(events),
        "minimum_completed_paths": MIN_PRIOR_PATHS,
    }
    hypothesis = build_target_hypothesis(
        list(events), symbol=request.scope.symbol, venue=request.scope.venue,
        target_price=request.target_price, horizon=request.horizon,
        invalidation_price=stop, degraded_spans=ctx.spans,
    )
    paths = hypothesis.get("prior_paths")
    completed = paths["touch"] + paths["no_touch"] if paths is not None else None
    ctx.coverage["target_history"].update(completed_paths=completed, path_counts=paths)
    for key in ("reference_price", "target_price", "invalidation_price", "ofi", "mid_change",
                "queue_imbalance", "spread"):
        value = hypothesis.get(key)
        hypothesis[key] = decimal_text(Decimal(value)) if value is not None else None
    issue = f"{hypothesis['hypothesis_id']}:{ctx.inputs.snapshot_id}:{lookback_ms}"
    return {
        **hypothesis,
        "hypothesis_id": f"target-{hashlib.sha256(issue.encode('ascii')).hexdigest()[:24]}",
        "reference_quote": quote.to_dict(),
        "price_unit": ctx.frame.tick.price_unit,
        "ofi_unit": "base_quantity",
        "as_of_quality": ctx.anchor.source_quality,
        "source_snapshot_id": ctx.inputs.snapshot_id,
        "publication_time_source": "not_recorded_offline",
        "decision_reason": _REASONS.get(hypothesis["reason"], "inconclusive"),
        "flow_window_ms": hypothesis.get("flow_window_ms"),
        "completed_comparable_paths": completed,
        "prior_paths": paths,
        "probability": None,
        "probability_reason": "exploratory_rule_not_calibrated",
        "semantics": "midpoint_touch_before_invalidation_exploratory",
    }


MIDPOINT_OPERATION = Operation(MidpointRequest, _parse, _run, TARGET_RULE_VERSION)
