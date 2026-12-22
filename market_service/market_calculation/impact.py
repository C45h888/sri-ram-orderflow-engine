"""Stage 2B offline OFI, observed depth and Route A/B impact diagnostics.

Replay uses the fixed 10/15/30-second UTC grid, an anchor-inclusive tape and
one available predecessor at the window boundary. Only fully contained,
closed, exact-feed buckets can contribute math. An empty bucket is not a
measured OFI zero. Detail lists show at most 24 recent rows in time order and
always expose their denominator and selection rule. Measured average depth
weights each eligible best-quote transition once (not buckets or wall time).
The existing Route A Decimal OLS/HC0 fit instead averages depth *per usable
observation* for its block-level mean, as required by the frozen fit method.

Separate lookback/observation and estimation windows default to 30 minutes;
lookback is capped at 360 minutes and observation/fit windows at 120 minutes.
All arithmetic uses the frame's fixed 50-digit context. Route B fits the
existing log-log depth model on earlier disjoint, proven blocks only, with
three distinct fit IDs/two positive distinct depths as the warm-up minimum.
Its current depth is the event mean of the latest eligible closed bucket, not
the mean of preceding fit blocks. Both impact routes describe fitted signed
displacement for one base interval; neither predicts a target, probability,
or fill. Route B uncertainty is not propagated. Unstable or over-budget
log-log extrapolation is withheld without changing Route A.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any, ClassVar, TypeVar

from market_service.microstructure.contracts import (
    DepthScalingFit, OFIInterval, PriceImpactFit, PriceImpactObservation,
)
from market_service.microstructure.fitting_common import (
    MIN_DEPTH_BLOCKS, MIN_OBSERVATIONS, replay_intervals,
)
from market_service.microstructure.fitting_composer import derive_price_delta
from market_service.microstructure.fitting_route_a import build_observations, fit_price_impact
from market_service.microstructure.fitting_route_b import fit_depth_scaling
from market_service.microstructure.ofi import DEPTH_ESTIMATOR, _event_depth

from .contracts import (
    INTERVAL_SECONDS, InvalidRequest, ScopedRequest, choice, decimal_text, integer,
    price, request_fields, token, wire_value,
)
from .fit_history import (
    MAX_EVIDENCE_ID_LENGTH, MAX_PRIOR_REFS, MIN_DISTINCT_DEPTHS, PriorFits,
    lookup_fit_evidence, price_fit_to_document, prior_fit_blocks,
)
from .frame import ARITHMETIC
from .operation import DomainDisposition, Operation, RunContext, failed, insufficient, refused

MAX_LOOKBACK_MINUTES = 360
MAX_FIT_WINDOW_MINUTES = 120
MAX_DETAIL_ROWS = 24
DEFAULT_DETAIL_ROWS = 12
DEFAULT_WINDOW_MINUTES = 30
_MINUTE_MS = 60_000
_BASE_QUANTITY = "base_quantity"


def _interval(body: dict) -> int:
    return choice(body, "interval_seconds", INTERVAL_SECONDS, default=10)


def _window(body: dict, field: str, *, maximum: int) -> int:
    return integer(body, field, default=DEFAULT_WINDOW_MINUTES, minimum=1, maximum=maximum)


def _limit(body: dict) -> int:
    return integer(body, "limit", default=DEFAULT_DETAIL_ROWS, minimum=1, maximum=MAX_DETAIL_ROWS)


@dataclass(frozen=True, slots=True)
class AverageDepthRequest(ScopedRequest):
    operation: ClassVar[str] = "average_depth"
    interval_seconds: int = 10
    lookback_minutes: int = DEFAULT_WINDOW_MINUTES

    def __post_init__(self) -> None:
        ScopedRequest.__post_init__(self)
        _interval({"interval_seconds": self.interval_seconds})
        _window({"lookback_minutes": self.lookback_minutes}, "lookback_minutes",
                maximum=MAX_LOOKBACK_MINUTES)


@dataclass(frozen=True, slots=True)
class OFIIntervalsRequest(AverageDepthRequest):
    operation: ClassVar[str] = "ofi_intervals"
    limit: int = DEFAULT_DETAIL_ROWS

    def __post_init__(self) -> None:
        AverageDepthRequest.__post_init__(self)
        _limit({"limit": self.limit})


@dataclass(frozen=True, slots=True)
class ObservationsRequest(ScopedRequest):
    operation: ClassVar[str] = "observations"
    interval_seconds: int = 10
    observation_window_minutes: int = DEFAULT_WINDOW_MINUTES
    limit: int = DEFAULT_DETAIL_ROWS

    def __post_init__(self) -> None:
        ScopedRequest.__post_init__(self)
        _interval({"interval_seconds": self.interval_seconds})
        _window({"observation_window_minutes": self.observation_window_minutes},
                "observation_window_minutes", maximum=MAX_FIT_WINDOW_MINUTES)
        _limit({"limit": self.limit})


@dataclass(frozen=True, slots=True)
class FitEvidenceRequest(ScopedRequest):
    operation: ClassVar[str] = "fit_evidence"
    evidence_id: str

    def __post_init__(self) -> None:
        ScopedRequest.__post_init__(self)
        token(self.evidence_id, "evidence_id", MAX_EVIDENCE_ID_LENGTH)


@dataclass(frozen=True, slots=True)
class PriceImpactFitRequest(ScopedRequest):
    operation: ClassVar[str] = "price_impact_fit"
    interval_seconds: int = 10
    fit_window_minutes: int = DEFAULT_WINDOW_MINUTES

    def __post_init__(self) -> None:
        ScopedRequest.__post_init__(self)
        _interval({"interval_seconds": self.interval_seconds})
        _window({"fit_window_minutes": self.fit_window_minutes}, "fit_window_minutes",
                maximum=MAX_FIT_WINDOW_MINUTES)


@dataclass(frozen=True, slots=True)
class DepthScalingFitRequest(PriceImpactFitRequest):
    operation: ClassVar[str] = "depth_scaling_fit"


@dataclass(frozen=True, slots=True)
class ImpactDiagnosticRequest(PriceImpactFitRequest):
    operation: ClassVar[str] = "impact_diagnostic"
    ofi_shock: Decimal | None = None

    def __post_init__(self) -> None:
        PriceImpactFitRequest.__post_init__(self)
        if self.ofi_shock is not None:
            value = self.ofi_shock
            if (type(value) is not Decimal or not value.is_finite()
                    or value.copy_abs() >= Decimal("1e12") or value.as_tuple().exponent < -12):
                raise InvalidRequest("invalid_decimal", "ofi_shock")


def _parse_intervals(body: dict) -> OFIIntervalsRequest:
    return OFIIntervalsRequest(
        request_fields(body, optional=("interval_seconds", "lookback_minutes", "limit")),
        _interval(body), _window(body, "lookback_minutes", maximum=MAX_LOOKBACK_MINUTES), _limit(body),
    )


def _parse_average_depth(body: dict) -> AverageDepthRequest:
    return AverageDepthRequest(
        request_fields(body, optional=("interval_seconds", "lookback_minutes")),
        _interval(body), _window(body, "lookback_minutes", maximum=MAX_LOOKBACK_MINUTES),
    )


def _parse_observations(body: dict) -> ObservationsRequest:
    return ObservationsRequest(
        request_fields(body, optional=("interval_seconds", "observation_window_minutes", "limit")),
        _interval(body), _window(body, "observation_window_minutes", maximum=MAX_FIT_WINDOW_MINUTES),
        _limit(body),
    )


def _parse_fit_evidence(body: dict) -> FitEvidenceRequest:
    return FitEvidenceRequest(
        request_fields(body, required=("evidence_id",)),
        token(body["evidence_id"], "evidence_id", MAX_EVIDENCE_ID_LENGTH),
    )


_FIT_OPTIONS = ("interval_seconds", "fit_window_minutes")
_FitRequest = TypeVar("_FitRequest", bound=PriceImpactFitRequest)


def _parse_fit(body: dict, request_type: type[_FitRequest]) -> _FitRequest:
    return request_type(
        request_fields(body, optional=_FIT_OPTIONS), _interval(body),
        _window(body, "fit_window_minutes", maximum=MAX_FIT_WINDOW_MINUTES),
    )


def _parse_price_impact_fit(body: dict) -> PriceImpactFitRequest:
    return _parse_fit(body, PriceImpactFitRequest)


def _parse_depth_scaling_fit(body: dict) -> DepthScalingFitRequest:
    return _parse_fit(body, DepthScalingFitRequest)


def _parse_impact_diagnostic(body: dict) -> ImpactDiagnosticRequest:
    return ImpactDiagnosticRequest(
        request_fields(body, optional=(*_FIT_OPTIONS, "ofi_shock")), _interval(body),
        _window(body, "fit_window_minutes", maximum=MAX_FIT_WINDOW_MINUTES),
        price(body["ofi_shock"], "ofi_shock", signed=True) if body.get("ofi_shock") is not None else None,
    )


def select_closed_intervals(
    ctx: RunContext, *, interval_seconds: int, lookback_ms: int,
) -> list[OFIInterval]:
    """Extract the preserved interval grid without scoring the anchor's open bucket."""
    with localcontext(ARITHMETIC):
        try:
            intervals = replay_intervals(
                list(ctx.window(lookback_ms, predecessor=True)),
                interval_ms=interval_seconds * 1_000, degraded_spans=ctx.spans,
            )
        except (ArithmeticError, ValueError) as exc:
            raise failed("replay_failed", error_type=type(exc).__name__) from exc
    return [item for item in intervals
            if ctx.as_of_ms - lookback_ms <= item.start_ts_ms < item.end_ts_ms <= ctx.as_of_ms]


def interval_coverage(ctx: RunContext, intervals: list[OFIInterval], lookback_ms: int) -> dict:
    exact = sum(item.quality == "exact_feed" for item in intervals)
    return {
        "requested_start_ms": max(0, ctx.as_of_ms - lookback_ms), "requested_end_ms": ctx.as_of_ms,
        "closed_start_ms": intervals[0].start_ts_ms if intervals else None,
        "closed_end_ms": intervals[-1].end_ts_ms if intervals else None,
        "intervals_in_window": len(intervals), "exact_intervals": exact,
        "degraded_intervals": len(intervals) - exact,
    }


def latest_exact_interval(intervals: list[OFIInterval]) -> OFIInterval | None:
    return next((row for row in reversed(intervals) if row.quality == "exact_feed"), None)


def _slice_summary(total: int, returned: int, selection: str) -> dict[str, Any]:
    return {"total": total, "returned": returned, "selection": selection,
            "capped": returned < total}


def _interval_document(item: OFIInterval) -> dict[str, Any]:
    doc = {name: getattr(item, name) for name in (
        "start_ts_ms", "end_ts_ms", "event_count", "first_update_id", "last_update_id", "quality",
    )}
    # Diagnostics can show the exclusion itself, not present absent/degraded
    # measurements as a zero OFI or an exact midpoint/depth.
    doc.update({name: getattr(item, name) if item.quality == "exact_feed" else None
                for name in ("ofi", "average_depth", "mid_start", "mid_end")})
    return wire_value(doc)


def _measure_window(ctx: RunContext, seconds: int, minutes: int) -> list[OFIInterval]:
    lookback_ms = minutes * _MINUTE_MS
    intervals = select_closed_intervals(ctx, interval_seconds=seconds, lookback_ms=lookback_ms)
    ctx.coverage["observation_window"] = coverage = interval_coverage(ctx, intervals, lookback_ms)
    if not coverage["exact_intervals"]:
        raise insufficient("no_eligible_observations", closed_intervals=len(intervals))
    return intervals


def run_ofi_intervals(request: OFIIntervalsRequest, ctx: RunContext) -> dict:
    intervals = _measure_window(ctx, request.interval_seconds, request.lookback_minutes)
    selected = intervals[-request.limit:]
    return {
        "interval_seconds": request.interval_seconds, "ofi_unit": _BASE_QUANTITY,
        "midpoint_unit": ctx.frame.tick.price_unit, "depth_unit": _BASE_QUANTITY,
        "depth_estimator": DEPTH_ESTIMATOR, "intervals": [_interval_document(row) for row in selected],
        "details": _slice_summary(len(intervals), len(selected), "latest_closed_chronological"),
    }


def run_average_depth(request: AverageDepthRequest, ctx: RunContext) -> dict:
    intervals = _measure_window(ctx, request.interval_seconds, request.lookback_minutes)
    eligible = {item.start_ts_ms for item in intervals if item.quality == "exact_feed"}
    interval_ms = request.interval_seconds * 1_000
    with localcontext(ARITHMETIC):
        total = Decimal(0)
        count = 0
        for event in ctx.window(request.lookback_minutes * _MINUTE_MS):
            if (event.current.exchange_ts_ms // interval_ms) * interval_ms in eligible:
                total += _event_depth(event)
                count += 1
        if not count:
            raise insufficient("no_eligible_observations")
        average = total / Decimal(count)
    return {
        "average_depth": decimal_text(average), "depth_unit": _BASE_QUANTITY,
        "depth_estimator": DEPTH_ESTIMATOR, "weighting": "one_per_best_quote_transition",
        "eligible_events": count, "eligible_intervals": len(eligible),
    }


def run_observations(request: ObservationsRequest, ctx: RunContext) -> dict:
    intervals = _measure_window(ctx, request.interval_seconds, request.observation_window_minutes)
    with localcontext(ARITHMETIC):
        rows, excluded = build_observations(intervals, tick_size=ctx.frame.tick.size)
    ctx.coverage["observation_window"].update(observations=len(rows), excluded_observations=excluded)
    if not rows:
        raise insufficient("no_eligible_observations", closed_intervals=len(intervals))
    selected = rows[-request.limit:]
    return {
        "interval_seconds": request.interval_seconds, "tick_size": decimal_text(ctx.frame.tick.size),
        "ofi_unit": _BASE_QUANTITY, "depth_unit": _BASE_QUANTITY,
        "depth_estimator": DEPTH_ESTIMATOR,
        "price_unit": ctx.frame.tick.price_unit, "displacement_unit": "ticks",
        "estimand": "same_interval_ofi_and_midpoint_change", "excluded_observations": excluded,
        "observations": wire_value(selected),
        "details": _slice_summary(len(rows), len(selected), "latest_eligible_chronological"),
    }


def estimate_price_impact(
    ctx: RunContext, intervals: list[OFIInterval], *, interval_seconds: int, coverage_key: str,
    require_usable: bool = True,
) -> tuple[PriceImpactFit, list[PriceImpactObservation]]:
    if not intervals:
        raise insufficient("fit_unusable", detail="no_closed_fit_intervals", observations=0,
                           required_observations=MIN_OBSERVATIONS)
    try:
        with localcontext(ARITHMETIC):
            fit, rows = fit_price_impact(
                intervals, symbol=ctx.frame.scope.symbol, venue=ctx.frame.scope.venue,
                tick_size=ctx.frame.tick.size, interval_seconds=interval_seconds,
            )
    except (ArithmeticError, ValueError) as exc:
        raise failed("fit_failed", error_type=type(exc).__name__) from exc
    ctx.coverage[coverage_key].update(
        observations=fit.n_observations, excluded_observations=fit.excluded_observations,
        fit_status=fit.status,
    )
    if require_usable and fit.status not in ("validated", "provisional"):
        raise insufficient(
            "fit_unusable", fit_status=fit.status, observations=fit.n_observations,
            required_observations=MIN_OBSERVATIONS, excluded_observations=fit.excluded_observations,
        )
    return fit, rows


def _current_fit_intervals(
    ctx: RunContext, interval_seconds: int, fit_window_minutes: int, *, coverage_key: str,
) -> list[OFIInterval]:
    span = fit_window_minutes * _MINUTE_MS
    intervals = select_closed_intervals(ctx, interval_seconds=interval_seconds, lookback_ms=span)
    ctx.coverage[coverage_key] = interval_coverage(ctx, intervals, span)
    return intervals


def _current_fit(
    ctx: RunContext, interval_seconds: int, fit_window_minutes: int, *, require_usable: bool = True,
) -> PriceImpactFit:
    intervals = _current_fit_intervals(ctx, interval_seconds, fit_window_minutes, coverage_key="fit")
    fit, _ = estimate_price_impact(ctx, intervals, interval_seconds=interval_seconds,
                                  coverage_key="fit", require_usable=require_usable)
    return fit


def run_price_impact_fit(request: PriceImpactFitRequest, ctx: RunContext) -> dict:
    fit = _current_fit(ctx, request.interval_seconds, request.fit_window_minutes)
    return {
        "fit": price_fit_to_document(fit), "ofi_unit": _BASE_QUANTITY,
        "depth_unit": _BASE_QUANTITY, "depth_estimator": DEPTH_ESTIMATOR,
        "depth_weighting": "equal_weight_per_usable_observation",
        "estimand": "same_interval_impact_diagnostic",
    }


def run_fit_evidence(request: FitEvidenceRequest, ctx: RunContext) -> dict:
    history = ctx.inputs.fit_history
    row, reason = lookup_fit_evidence(
        history, scope=ctx.frame.scope, tick_size=ctx.frame.tick.size, read_at_ms=ctx.frame.read_at_ms,
        as_of_ms=ctx.as_of_ms, evidence_id=request.evidence_id,
    )
    if reason in ("fit_history_scope_mismatch", "fit_history_cutoff_after_read", "tick_mismatch",
                  "incompatible_method", "incompatible_fit_context", "interval_mismatch", "invalid_fit_clock"):
        raise refused(reason, evidence_id=request.evidence_id)
    if reason == "conflicting_evidence_id":
        raise failed(reason, evidence_id=request.evidence_id)
    if reason is not None:
        raise insufficient(reason, evidence_id=request.evidence_id)
    assert history is not None and row is not None and row.price_impact_fit is not None
    proof = history.quality_proof(row)
    return {
        "evidence_id": row.evidence_id, "lookup": "exact", "source": row.reference(),
        "generated_at_ms": row.generated_at_ms, "depth_estimator": row.depth_estimator,
        "ofi_unit": _BASE_QUANTITY, "depth_unit": _BASE_QUANTITY,
        "quality_status": "offline_proven" if proof else "unproved",
        "quality_receipt": {"proof_id": proof.proof_id, "evidence_type": proof.evidence_type} if proof else None,
        "fit": price_fit_to_document(row.price_impact_fit),
    }


@dataclass(frozen=True, slots=True)
class DepthEstimate:
    fit: DepthScalingFit | None
    prior: PriorFits
    reason: str | None


def _compact(value: Decimal) -> bool:
    # Limit the possible expansion on the fixed-point wire without rounding a
    # required field. Observed qty/tick bounds are many orders smaller.
    return value.is_finite() and (value.is_zero() or -180 <= value.adjusted() <= 64)


def estimate_depth_scaling(
    ctx: RunContext, current: PriceImpactFit, *, coverage_key: str = "fit_history",
) -> DepthEstimate:
    history = ctx.inputs.fit_history
    prior = prior_fit_blocks(
        history, scope=ctx.frame.scope, tick_size=ctx.frame.tick.size,
        interval_seconds=current.interval_seconds, read_at_ms=ctx.frame.read_at_ms,
        as_of_ms=ctx.as_of_ms, current_fit_start_ms=current.window_start_ms, current_fit_id=current.fit_id,
    )
    blocks = [row.price_impact_fit for row in prior.rows if row.price_impact_fit is not None]
    depths = [fit.mean_ad for fit in blocks if fit.mean_ad is not None]
    ctx.coverage[coverage_key] = {
        "returned_rows": len(history.rows) if history is not None else None,
        "source_capped": history.capped if history is not None else None,
        "current_fit_start_ms": current.window_start_ms, "usable_blocks": len(blocks),
        "required_blocks": MIN_DEPTH_BLOCKS, "required_distinct_depths": MIN_DISTINCT_DEPTHS,
        "distinct_depths": len({fit.mean_ad for fit in blocks}),
        "prior_fit_depth_min": decimal_text(min(depths)) if depths else None,
        "prior_fit_depth_max": decimal_text(max(depths)) if depths else None,
        "exclusions": dict(prior.excluded), "selection": "earliest_finishing_disjoint_blocks",
    }
    if prior.reason is not None:
        return DepthEstimate(None, prior, prior.reason)
    try:
        with localcontext(ARITHMETIC):
            fit = fit_depth_scaling(blocks, symbol=current.symbol, venue=current.venue)
    except (ArithmeticError, ValueError):
        return DepthEstimate(None, prior, "depth_fit_unstable")
    if (fit.status not in ("validated", "provisional") or fit.c is None or fit.c <= 0
            or fit.lambda_ is None or any(not _compact(value) for value in (
                fit.c, fit.lambda_, fit.stderr_lambda, fit.r2,
            ) if value is not None)):
        return DepthEstimate(None, prior, "depth_fit_unusable")
    return DepthEstimate(fit, prior, None)


def depth_support(estimate: DepthEstimate, current_depth: Decimal | None) -> dict[str, Any]:
    """Compare the current interval mean with the prior block-mean fit range."""
    depths = [row.price_impact_fit.mean_ad for row in estimate.prior.rows
              if row.price_impact_fit is not None and row.price_impact_fit.mean_ad is not None]
    low = min(depths) if depths else None
    high = max(depths) if depths else None
    within = None if low is None or high is None or current_depth is None else low <= current_depth <= high
    return {
        "prior_fit_depth_min": decimal_text(low) if low is not None else None,
        "prior_fit_depth_max": decimal_text(high) if high is not None else None,
        "current_depth_within_prior_fit_support": within,
        "depth_extrapolation": None if within is None else not within,
        "depth_support_comparison": "current_interval_mean_vs_prior_block_means",
    }


def depth_fit_summary(ctx: RunContext, estimate: DepthEstimate) -> dict[str, Any]:
    fit = estimate.fit
    history = ctx.inputs.fit_history
    assert fit is not None and history is not None
    references = []
    for row in estimate.prior.rows[-MAX_PRIOR_REFS:]:
        proof = history.quality_proof(row)
        assert proof is not None and row.price_impact_fit is not None
        references.append({
            **row.reference(), "fit_id": row.price_impact_fit.fit_id,
            "proof_id": proof.proof_id, "evidence_type": proof.evidence_type,
        })
    support = depth_support(estimate, None)
    return wire_value({
        **{name: getattr(fit, name) for name in (
            "schema_version", "fit_id", "symbol", "venue", "c", "stderr_lambda", "r2", "n_blocks",
            "fit_ids", "depth_estimator", "model_version", "status",
        )}, "lambda": fit.lambda_, "prior_evidence": references,
        "prior_fit_depth_min": support["prior_fit_depth_min"],
        "prior_fit_depth_max": support["prior_fit_depth_max"],
        "prior_evidence_details": _slice_summary(
            len(estimate.prior.rows), len(references), "latest_eligible_chronological",
        ),
    })


def implied_depth_beta(fit: DepthScalingFit, depth: Decimal | None) -> tuple[Decimal | None, str | None]:
    if depth is None:
        return None, "current_depth_unavailable"
    if depth <= 0:
        return None, "current_depth_nonpositive"
    assert fit.c is not None and fit.lambda_ is not None
    try:
        with localcontext(ARITHMETIC):
            beta = fit.c * (-fit.lambda_ * depth.ln()).exp()
    except (ArithmeticError, ValueError):
        return None, "implied_beta_unusable"
    if beta <= 0 or not _compact(beta):
        return None, "implied_beta_unusable"
    return beta, None


def run_depth_scaling_fit(request: DepthScalingFitRequest, ctx: RunContext) -> dict:
    # A standalone depth fit needs the current *extent* to separate the
    # samples, not a usable current slope; impact composition needs both.
    current = _current_fit(ctx, request.interval_seconds, request.fit_window_minutes, require_usable=False)
    estimate = estimate_depth_scaling(ctx, current)
    if estimate.reason is not None:
        raise insufficient(
            estimate.reason, required=MIN_DEPTH_BLOCKS, usable=len(estimate.prior.rows),
            required_distinct_depths=MIN_DISTINCT_DEPTHS,
        )
    return {
        "fit": depth_fit_summary(ctx, estimate), "current_fit_id": current.fit_id,
        "current_fit_start_ms": current.window_start_ms, "interval_seconds": request.interval_seconds,
        "tick_size": decimal_text(ctx.frame.tick.size), "depth_unit": _BASE_QUANTITY,
        "ofi_unit": _BASE_QUANTITY, "estimand": "log_log_of_positive_block_beta_and_depth",
    }


def unavailable_component(reason: str) -> dict:
    return {"status": "unavailable", "reason": reason, "result": None}


def _ok_component(result: dict) -> dict:
    return {"status": "ok", "reason": None, "result": result}


def _diagnostic(
    ctx: RunContext, *, interval_seconds: int, fit_window_minutes: int, ofi_shock: Decimal | None,
    optional: bool = False,
) -> dict:
    latest = None
    try:
        intervals = _current_fit_intervals(ctx, interval_seconds, fit_window_minutes, coverage_key="impact_fit")
        latest = latest_exact_interval(intervals)
        if ofi_shock is None and latest is None:
            raise insufficient("observed_ofi_unavailable")
        fit, _ = estimate_price_impact(ctx, intervals, interval_seconds=interval_seconds, coverage_key="impact_fit")
    except DomainDisposition as exc:
        # An optional component may be unavailable for admissible thin or
        # refused evidence. An arithmetic/operational fault must fail the
        # composite instead of masquerading as missing market evidence.
        if not optional or exc.status == "error":
            raise
        reason = exc.reason.code
        return {
            "status": "unavailable", "reason": reason,
            "route_a": unavailable_component(reason), "route_b": unavailable_component(reason),
            "agreement": {"status": "unavailable", "reason": reason, "absolute_difference_ticks": None},
            "ofi_input": _ofi_input(latest, ofi_shock), "estimand": "same_interval_impact_diagnostic",
            "interval_seconds": interval_seconds,
        }
    if ofi_shock is None:
        assert latest is not None
        ofi = latest.ofi
    else:
        ofi = ofi_shock
    raw = derive_price_delta(fit, ofi=ofi, tick_size=ctx.frame.tick.size)["route_a_direct"]
    route_a = _ok_component({
        name: decimal_text(Decimal(value)) if isinstance(value, str) else value
        for name, value in raw.items()
        if name in ("delta_ticks", "delta_quote", "band_95_ticks", "alpha", "beta", "stderr_beta", "r2")
    } | {name: raw[name] for name in (
        "fit_id", "fit_status", "n_observations", "uncertainty_type", "prediction_interval",
    )})
    depth = latest.average_depth if latest else None
    estimate = estimate_depth_scaling(ctx, fit, coverage_key="impact_fit_history")
    route_b = unavailable_component(estimate.reason or "insufficient_prior_blocks")
    agreement = {"status": "unavailable", "absolute_difference_ticks": None, "reason": route_b["reason"]}
    if estimate.fit is not None:
        beta, reason = implied_depth_beta(estimate.fit, depth)
        if beta is None:
            route_b = unavailable_component(reason or "implied_beta_unusable")
            agreement["reason"] = route_b["reason"]
        else:
            assert latest is not None and depth is not None
            with localcontext(ARITHMETIC):
                delta = fit.alpha + beta * ofi
                difference = abs(Decimal(raw["delta_ticks"]) - delta)
            route_b = _ok_component({
                "delta_ticks": decimal_text(delta), "delta_quote": decimal_text(delta * ctx.frame.tick.size),
                "beta_implied": decimal_text(beta), "current_depth": decimal_text(depth),
                "depth_interval_start_ms": latest.start_ts_ms, "depth_interval_end_ms": latest.end_ts_ms,
                "fit": depth_fit_summary(ctx, estimate), "uncertainty_status": "not_propagated",
                **depth_support(estimate, depth),
            })
            agreement = {
                "status": "diagnostic", "reason": None,
                "absolute_difference_ticks": decimal_text(difference),
            }
    return {
        "status": "ok", "reason": None, "route_a": route_a, "route_b": route_b, "agreement": agreement,
        "ofi_input": _ofi_input(latest, ofi_shock), "estimand": "same_interval_impact_diagnostic",
        "interval_seconds": interval_seconds, "tick_size": decimal_text(ctx.frame.tick.size),
        "price_unit": ctx.frame.tick.price_unit, "displacement_unit": "ticks", "depth_unit": _BASE_QUANTITY,
        "assumptions": ["linear_same_interval_impact", "route_b_reuses_route_a_intercept",
                        "diagnostic_not_point_prediction"],
    }


def _ofi_input(latest: OFIInterval | None, ofi_shock: Decimal | None) -> dict:
    observed = ofi_shock is None
    value = (latest.ofi if latest else None) if observed else ofi_shock
    return {
        "kind": "observed_closed_interval" if observed else "hypothetical",
        "value": decimal_text(value) if value is not None else None, "unit": _BASE_QUANTITY,
        "interval_start_ms": latest.start_ts_ms if latest and observed else None,
        "interval_end_ms": latest.end_ts_ms if latest and observed else None,
    }


def impact_components(
    ctx: RunContext, *, interval_seconds: int = 10, fit_window_minutes: int = DEFAULT_WINDOW_MINUTES,
    ofi_shock: Decimal | None = None,
) -> dict:
    """Optional same-frame components for a composite, with no synthetic observed OFI."""
    return _diagnostic(ctx, interval_seconds=interval_seconds, fit_window_minutes=fit_window_minutes,
                       ofi_shock=ofi_shock, optional=True)


def run_impact_diagnostic(request: ImpactDiagnosticRequest, ctx: RunContext) -> dict:
    return _diagnostic(ctx, interval_seconds=request.interval_seconds, fit_window_minutes=request.fit_window_minutes,
                       ofi_shock=request.ofi_shock)


OPERATIONS: tuple[Operation, ...] = (
    Operation(OFIIntervalsRequest, _parse_intervals, run_ofi_intervals, "ofi-intervals-v1"),
    Operation(AverageDepthRequest, _parse_average_depth, run_average_depth, "average-depth-v1"),
    Operation(ObservationsRequest, _parse_observations, run_observations, "ofi-observations-v1"),
    Operation(FitEvidenceRequest, _parse_fit_evidence, run_fit_evidence, "ledger-fit-evidence-v1"),
    Operation(PriceImpactFitRequest, _parse_price_impact_fit, run_price_impact_fit, "price-impact-fit-v1"),
    Operation(DepthScalingFitRequest, _parse_depth_scaling_fit, run_depth_scaling_fit, "depth-scaling-fit-v1"),
    Operation(ImpactDiagnosticRequest, _parse_impact_diagnostic, run_impact_diagnostic, "impact-diagnostic-v1"),
)
