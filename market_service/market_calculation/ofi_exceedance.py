"""Offline empirical OFI exceedance on one frozen best-quote frame.

The Route A fit and OFI distribution have separate lookbacks. Only contiguous,
closed, exact-feed buckets can supply rolling horizon OFI. Windows overlap and
are not independent trials. Score the signed model-implied move ``n*alpha +
beta*sum(OFI)`` on the requested side (not necessarily the same side of OFI
when beta is negative). This is a historical flow exceedance, never a target-
touch probability; applying one base-interval beta across the horizon assumes
unproved linear impact scaling. Beta ± 1.96 HC0 SE is a sensitivity exercise,
not a price confidence band. Optional Route B shares the same flow windows and
Route A intercept, replaces beta with the prior depth fit at the latest
eligible closed depth, and has no propagated uncertainty.
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal, localcontext
from typing import Any

from market_service.microstructure.contracts import OFIInterval
from market_service.microstructure.fitting_common import (
    MIN_SCENARIO_WINDOWS, PRECISION, _scenario_required_ofi,
)
from market_service.microstructure.microprice import mid

from .contracts import CalculationEnvelope, OFIRequest, _parse_ofi, decimal_text, wire_value
from .frame import ARITHMETIC, FrozenFrame
from .impact import (
    depth_fit_summary, depth_support, estimate_depth_scaling, estimate_price_impact, implied_depth_beta,
    interval_coverage, latest_exact_interval, select_closed_intervals, unavailable_component,
)
from .operation import POLICY_VERSION, Operation, RunContext, insufficient, refused

METHOD_VERSION = "ofi-exceedance-v2"


def _rolling_ofi(
    intervals: list[OFIInterval], *, horizon_intervals: int, interval_ms: int,
) -> tuple[list[Decimal], int]:
    """Linear-time rolling sums; reset on either quality or grid discontinuity."""
    if horizon_intervals <= 0 or interval_ms <= 0:
        raise ValueError("positive horizon and interval sizes are required")
    active: deque[Decimal] = deque()
    total = Decimal(0)
    sums = []
    previous_end = None
    for item in intervals:
        exact = (item.quality == "exact_feed" and item.event_count > 0
                 and item.end_ts_ms - item.start_ts_ms == interval_ms)
        if not exact or (previous_end is not None and item.start_ts_ms != previous_end):
            active.clear()
            total = Decimal(0)
        previous_end = item.end_ts_ms
        if not exact:
            continue
        if len(active) == horizon_intervals:
            total -= active.popleft()
        active.append(item.ofi)
        total += item.ofi
        if len(active) == horizon_intervals:
            sums.append(total)
    possible = max(0, len(intervals) - horizon_intervals + 1)
    return sums, possible - len(sums)


def _hits(
    sums: list[Decimal], delta_ticks: Decimal, drift_ticks: Decimal, beta: Decimal,
) -> int:
    if delta_ticks > 0:
        return sum(drift_ticks + beta * total >= delta_ticks for total in sums)
    return sum(drift_ticks + beta * total <= delta_ticks for total in sums)


def _sensitivity(
    sums: list[Decimal], delta_ticks: Decimal, drift_ticks: Decimal,
    beta: Decimal, stderr_beta: Decimal | None,
) -> tuple[list[Decimal] | None, list[Decimal] | None, str | None]:
    if stderr_beta is None:
        return None, None, "standard_error_unavailable"
    half_width = Decimal("1.96") * stderr_beta
    edges = (beta - half_width, beta + half_width)
    requirements = []
    for edge in edges:
        required = _scenario_required_ofi(delta_ticks, drift_ticks, edge)
        if required is None or edge * beta <= 0:
            return None, None, "beta_band_crosses_zero" if edge * beta <= 0 else "beta_band_near_zero"
        requirements.append(required)
    rates = [Decimal(_hits(sums, delta_ticks, drift_ticks, edge)) / Decimal(len(sums)) for edge in edges]
    return sorted(requirements), sorted(rates), None


def run_ofi_exceedance(request: OFIRequest, ctx: RunContext) -> dict[str, Any]:
    interval_ms = request.interval_seconds * 1_000
    if request.horizon_ms % interval_ms:
        raise refused("horizon_interval_mismatch", horizon_ms=request.horizon_ms, interval_ms=interval_ms)
    tick_size = ctx.frame.tick.size
    with localcontext(ARITHMETIC):
        reference_mid = mid(ctx.anchor.current)
    if request.target_price == reference_mid:
        raise refused("target_eq_current", reference_mid=decimal_text(reference_mid))

    fit_window_ms = request.fit_window_minutes * 60_000
    distribution_window_ms = request.distribution_lookback_minutes * 60_000
    ctx.coverage.update(requested_fit_window_ms=fit_window_ms,
                        requested_distribution_lookback_ms=distribution_window_ms)
    closed = select_closed_intervals(
        ctx, interval_seconds=request.interval_seconds, lookback_ms=max(fit_window_ms, distribution_window_ms),
    )
    fit_intervals = [item for item in closed if item.start_ts_ms >= ctx.as_of_ms - fit_window_ms]
    distribution = [item for item in closed if item.start_ts_ms >= ctx.as_of_ms - distribution_window_ms]
    horizon_intervals = request.horizon_ms // interval_ms
    with localcontext(ARITHMETIC):
        # Quote quantities and event budgets make OFI summation exact at this
        # precision; incrementally removing a bucket does not round the sum.
        sums, degraded = _rolling_ofi(distribution, horizon_intervals=horizon_intervals,
                                     interval_ms=interval_ms)
    overlap_intervals = sum(item.start_ts_ms >= ctx.as_of_ms - min(fit_window_ms, distribution_window_ms)
                            for item in closed)
    usable = len(sums)
    ctx.coverage.update({
        "fit": interval_coverage(ctx, fit_intervals, fit_window_ms),
        "distribution": {
            **interval_coverage(ctx, distribution, distribution_window_ms),
            "horizon_intervals": horizon_intervals, "usable_windows": usable, "degraded_windows": degraded,
        },
        "fit_distribution_overlap_intervals": overlap_intervals,
    })
    fit, _ = estimate_price_impact(ctx, fit_intervals, interval_seconds=request.interval_seconds,
                                  coverage_key="fit")
    if usable < MIN_SCENARIO_WINDOWS:
        raise insufficient("insufficient_windows", required=MIN_SCENARIO_WINDOWS, usable=usable,
                           degraded=degraded, horizon_intervals=horizon_intervals)
    with localcontext(ARITHMETIC):
        delta_ticks = (request.target_price - reference_mid) / tick_size
        drift_ticks = Decimal(horizon_intervals) * fit.alpha
        required_ofi = _scenario_required_ofi(delta_ticks, drift_ticks, fit.beta)
        if required_ofi is None:
            raise insufficient("fit_unusable", detail="beta_zero")
        hits = _hits(sums, delta_ticks, drift_ticks, fit.beta)
        exceedance = Decimal(hits) / Decimal(usable)
        requirement_band, exceedance_band, band_reason = _sensitivity(
            sums, delta_ticks, drift_ticks, fit.beta, fit.stderr_beta,
        )

    estimate = estimate_depth_scaling(ctx, fit)
    route_b = unavailable_component(estimate.reason or "insufficient_prior_blocks")
    if estimate.fit is not None:
        current = latest_exact_interval(fit_intervals)
        depth = current.average_depth if current is not None else None
        implied, reason = implied_depth_beta(estimate.fit, depth)
        if implied is None:
            route_b = unavailable_component(reason or "implied_beta_unusable")
        else:
            assert current is not None and depth is not None
            with localcontext(ARITHMETIC):
                required_b = _scenario_required_ofi(delta_ticks, drift_ticks, implied)
                if required_b is None:
                    route_b = unavailable_component("implied_beta_unusable")
                else:
                    hits_b = _hits(sums, delta_ticks, drift_ticks, implied)
                    route_b = {"status": "ok", "reason": None, "result": {
                        "beta_implied": implied, "required_ofi": required_b,
                        "exceedance": Decimal(hits_b) / Decimal(usable), "hits": hits_b,
                        "usable_windows": usable, "degraded_windows": degraded,
                        "required_ofi_range": None, "exceedance_range": None,
                        "uncertainty_status": "not_propagated",
                        "fit_id": estimate.fit.fit_id, "fit_status": estimate.fit.status,
                        "current_depth": depth, "depth_unit": "base_quantity",
                        "depth_interval_start_ms": current.start_ts_ms,
                        "depth_interval_end_ms": current.end_ts_ms,
                        "fit": depth_fit_summary(ctx, estimate),
                        **depth_support(estimate, depth),
                    }}

    return wire_value({
        "target_price": request.target_price, "reference_mid": reference_mid,
        "price_unit": ctx.frame.tick.price_unit, "tick_size": tick_size,
        "direction": "up" if delta_ticks > 0 else "down", "delta_ticks": delta_ticks,
        "required_ofi": required_ofi, "ofi_unit": "base_quantity", "required_ofi_range": requirement_band,
        "exceedance": exceedance, "exceedance_range": exceedance_band, "band_reason": band_reason,
        "hits": hits, "usable_windows": usable, "degraded_windows": degraded,
        "horizon": request.horizon, "horizon_intervals": horizon_intervals,
        "interval_seconds": request.interval_seconds, "drift_ticks": drift_ticks,
        "fit_id": fit.fit_id, "fit_status": fit.status, "fit_input_hash": fit.input_hash,
        "fit_model_version": fit.model_version, "fit_price_unit": fit.price_unit,
        "fit_alpha": fit.alpha, "fit_beta": fit.beta, "fit_stderr_beta": fit.stderr_beta,
        "fit_r2": fit.r2, "fit_residual_std": fit.residual_std,
        "fit_heteroskedasticity_flag": fit.heteroskedasticity_flag,
        "fit_observations": fit.n_observations, "fit_excluded_observations": fit.excluded_observations,
        "route_b": route_b, "expires_at_ms": ctx.as_of_ms + request.horizon_ms,
        "semantics": "empirical_ofi_exceedance",
        "probability_note": "Historical flow exceedance is not a target-touch probability.",
        "band_semantics": "beta_standard_error_sensitivity_not_price_confidence",
        "forecast_type": "scenario_extrapolation", "horizon_regime": "long",
        "window_independence": "overlapping_rolling_windows",
        "fit_distribution_overlap_intervals": overlap_intervals,
        "arithmetic_precision": PRECISION, "rounding": "none",
        "assumptions": ["linear_impact_scaling", "rolling_windows_overlap", "scale_invariance_unproved",
                        "native_forward_target_not_used"],
        "scale_assumption": ("β fitted per base interval applied linearly over the horizon "
                             "(Δ_req = n·α + β·OFI_total); impact scale-invariance assumed, not proven"),
    })


OFI_OPERATION = Operation(OFIRequest, _parse_ofi, run_ofi_exceedance, METHOD_VERSION,
                          policy_version=POLICY_VERSION)


def evaluate_ofi_exceedance(request: OFIRequest, frame: FrozenFrame) -> CalculationEnvelope:
    """Preserve the original two-argument offline API and shared registry gates."""
    if not isinstance(request, OFIRequest) or not isinstance(frame, FrozenFrame):
        raise TypeError("evaluate_ofi_exceedance requires typed request and frame objects")
    from .registry import evaluate

    return evaluate(request, frame)
