"""Empirical OFI exceedance on closed, contiguous base intervals.

The published Decimal flow requirement is the inclusive comparison boundary.
Multiplying a window back by a rounded coefficient can lose equality, for
example when three units of flow are required at a slope of one third.
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal, Inexact, localcontext
from typing import Any

from .contracts import DepthScalingFit, OFIInterval, PriceImpactFit
from .fitting_common import (
    ARITHMETIC, MAX_SCENARIO_INTERVALS, MIN_SCENARIO_WINDOWS, SCENARIO_HORIZONS, _s,
    _scenario_required_ofi,
)
from .fitting_route_a import check_price_fit
from .fitting_route_b import depth_slope

METHOD_VERSION = "ofi-exceedance-v3"


def rolling_ofi(
    intervals: list[OFIInterval], *, horizon_intervals: int, interval_ms: int,
    expected_market: tuple[str, str] | None = None,
) -> tuple[list[Decimal], int]:
    """Return eligible rolling sums and the number of rejected candidate windows.

    Each candidate spans exactly horizon_intervals supplied rows. Missing
    time breaks the run without inserting hypothetical observations.
    """
    if (type(horizon_intervals) is not int or horizon_intervals <= 0
            or type(interval_ms) is not int or interval_ms <= 0):
        raise ValueError("positive horizon and interval sizes are required")
    if len(intervals) > MAX_SCENARIO_INTERVALS:
        raise ValueError(f"scenario_interval_budget_exceeded: maximum {MAX_SCENARIO_INTERVALS} intervals")
    active: deque[Decimal] = deque()
    total = Decimal(0)
    sums: list[Decimal] = []
    previous_end = None
    with localcontext(ARITHMETIC) as context:
        # The bounded frame fits exactly. For a direct call reject precision
        # loss before evicting an old value can corrupt subsequent sums.
        context.traps[Inexact] = True
        for item in intervals:
            if expected_market is None:
                expected_market = item.symbol, item.venue
            elif (item.symbol, item.venue) != expected_market:
                raise ValueError("scenario_scope_mismatch: intervals and fit must share one instrument")
            exact = (item.quality == "exact_feed" and type(item.event_count) is int
                     and item.event_count > 0 and item.start_ts_ms % interval_ms == 0
                     and item.end_ts_ms - item.start_ts_ms == interval_ms)
            if not exact or (previous_end is not None and item.start_ts_ms != previous_end):
                active.clear()
                total = Decimal(0)
            previous_end = item.end_ts_ms
            if not exact:
                continue
            if not isinstance(item.ofi, Decimal) or not item.ofi.is_finite():
                raise ValueError("invalid_scenario_ofi: expected finite Decimal flow")
            try:
                if len(active) == horizon_intervals:
                    total -= active.popleft()
                active.append(item.ofi)
                total += item.ofi
            except ArithmeticError as exc:
                raise ValueError("invalid_scenario_ofi: rolling sum exceeds precision") from exc
            if len(active) == horizon_intervals:
                sums.append(total)
    possible = max(0, len(intervals) - horizon_intervals + 1)
    return sums, possible - len(sums)


def inclusive_hits(
    sums: list[Decimal], required_ofi: Decimal, *, delta_ticks: Decimal, beta: Decimal,
) -> int:
    """Count windows meeting a usable slope's signed flow requirement."""
    if (delta_ticks > 0) == (beta > 0):
        return sum(total >= required_ofi for total in sums)
    return sum(total <= required_ofi for total in sums)


def beta_sensitivity(
    sums: list[Decimal], delta_ticks: Decimal, drift_ticks: Decimal,
    beta: Decimal, stderr_beta: Decimal | None,
) -> tuple[list[Decimal] | None, list[Decimal] | None, str | None]:
    """Score both beta edges on the same eligible population as the point fit."""
    if stderr_beta is None:
        return None, None, "standard_error_unavailable"
    requirements, rates = [], []
    with localcontext(ARITHMETIC):
        half_width = Decimal("1.96") * stderr_beta
        for edge in (beta - half_width, beta + half_width):
            if edge * beta <= 0:
                return None, None, "beta_band_crosses_zero"
            required = _scenario_required_ofi(delta_ticks, drift_ticks, edge)
            if required is None:
                return None, None, "beta_band_near_zero"
            requirements.append(required)
            hits = inclusive_hits(sums, required, delta_ticks=delta_ticks, beta=edge)
            rates.append(Decimal(hits) / len(sums))
    return sorted(requirements), sorted(rates), None


def _depth_exceedance(
    depth_fit: DepthScalingFit | None, depth: Decimal | None, sums: list[Decimal],
    delta_ticks: Decimal, drift_ticks: Decimal, price_fit: PriceImpactFit,
) -> dict[str, Any]:
    """Project the optional depth fit onto the same rolling windows as Route A."""
    if depth_fit is None:
        return {"status": "unavailable", "reason": "depth scaling insufficient"}
    beta = depth_slope(depth_fit, depth, symbol=price_fit.symbol, venue=price_fit.venue)
    if beta is None:
        return {"status": "unavailable", "reason": "incompatible or unusable depth scaling"}
    required = _scenario_required_ofi(delta_ticks, drift_ticks, beta)
    if required is None:
        return {"status": "unavailable", "reason": "implied β indistinguishable from zero"}
    hits = inclusive_hits(sums, required, delta_ticks=delta_ticks, beta=beta)
    return {
        "status": "derived_ok", "beta_implied": _s(beta), "required_ofi": _s(required),
        "exceedance": _s(Decimal(hits) / len(sums)), "fit_id": depth_fit.fit_id,
        "fit_status": depth_fit.status, "uncertainty_status": "not_propagated",
    }


def evaluate_scenario(
    target_price: Decimal,
    current_price: Decimal,
    tick_size: Decimal,
    price_fit: PriceImpactFit,
    intervals: list[OFIInterval],
    *,
    interval_seconds: int,
    horizon: str,
    depth_fit: DepthScalingFit | None = None,
    average_depth: Decimal | None = None,
) -> dict[str, Any]:
    """Evaluate a price-target scenario against FITTED models + tape — pure.

    Requirement from the fit, empirical rate from the tape: required horizon
    flow ``OFI_req = (Δ_req − n·α)/β`` vs the empirical distribution of
    rolling ``n``-interval OFI sums (``n = horizon/interval_seconds``).
    Exceedance is inclusive, with the flow tail reversed for negative beta.
    The beta sensitivity exercise (β±1.96·SE) reports two endpoint ranges.
    Raises ValueError on gate-failed fits, degenerate inputs, or thin
    tapes — deriving from those would be fabrication.
    """
    if price_fit.status not in ("validated", "provisional"):
        raise ValueError(
            f"cannot evaluate scenario from {price_fit.status} price fit {price_fit.fit_id}"
        )
    check_price_fit(price_fit, tick_size, interval_seconds)
    if not all(v.is_finite() and v > 0 for v in (target_price, current_price)):
        raise ValueError("target and current prices must be finite and positive")
    if horizon not in SCENARIO_HORIZONS:
        raise ValueError(
            f"bad_horizon: {horizon!r}; expected one of {sorted(SCENARIO_HORIZONS)}"
        )
    horizon_s = SCENARIO_HORIZONS[horizon]
    if type(interval_seconds) is not int or interval_seconds <= 0:
        raise ValueError("interval_seconds must be a positive integer")
    if horizon_s % interval_seconds != 0:
        raise ValueError(
            f"horizon {horizon} is not a multiple of {interval_seconds}s intervals"
        )
    if not intervals:
        raise ValueError("no_intervals: empty OFI tape")
    with localcontext(ARITHMETIC):
        delta_req = (target_price - current_price) / tick_size
        if delta_req == 0:
            raise ValueError("target_eq_current: target price equals current price")
        direction = "up" if delta_req > 0 else "down"
        n = horizon_s // interval_seconds
        drift = Decimal(n) * price_fit.alpha
        required = _scenario_required_ofi(delta_req, drift, price_fit.beta)
        if required is None:
            raise ValueError(
                "beta_zero: fitted β indistinguishable from zero — "
                "no finite flow reaches the target (H0 holds)"
            )
        usable, degraded = rolling_ofi(
            intervals, horizon_intervals=n, interval_ms=interval_seconds * 1_000,
            expected_market=(price_fit.symbol, price_fit.venue),
        )
        if len(usable) < MIN_SCENARIO_WINDOWS:
            raise ValueError(
                f"insufficient_windows: {len(usable)} usable horizon windows "
                f"(need ≥{MIN_SCENARIO_WINDOWS}, {degraded} degraded excluded)"
            )
        hits = inclusive_hits(usable, required, delta_ticks=delta_req, beta=price_fit.beta)
        exceedance = Decimal(hits) / len(usable)
        requirements, rates, band_reason = beta_sensitivity(
            usable, delta_req, drift, price_fit.beta, price_fit.stderr_beta,
        )
        band_note = {
            None: None,
            "standard_error_unavailable": "stderr_beta null: no band range",
            "beta_band_crosses_zero": "band edge crosses β=0: requirement range undefined on one side",
            "beta_band_near_zero": "band edge near β=0: requirement range undefined on one side",
        }[band_reason]
        route_b = _depth_exceedance(depth_fit, average_depth, usable, delta_req, drift, price_fit)
        return {
            "method_version": METHOD_VERSION,
            "direction": direction,
            "current_price": str(current_price),
            "target_price": str(target_price),
            "delta_req_ticks": _s(delta_req),
            "horizon": horizon,
            "n_intervals": n,
            "drift_ticks": _s(drift),
            "required_ofi": _s(required),
            "required_ofi_range": [_s(item) for item in requirements] if requirements is not None else None,
            "exceedance": _s(exceedance),
            "exceedance_range": [_s(item) for item in rates] if rates is not None else None,
            "exceedance_hits": hits,
            "n_windows_usable": len(usable),
            "n_windows_degraded": degraded,
            "band_note": band_note,
            "route_b": route_b,
            "fit_id": price_fit.fit_id,
            "fit_status": price_fit.status,
            "r2": str(price_fit.r2) if price_fit.r2 is not None else None,
            "heteroskedasticity_flag": price_fit.heteroskedasticity_flag,
            "tick_size": str(tick_size),
            "forecast_type": "scenario_extrapolation",
            "horizon_regime": "long",
            "probability_semantics": "empirical_ofi_exceedance",
            "assumptions": {
                "linear_impact_scaling": True,
                "scale_invariance_proven": False,
                "native_forward_target_used": False,
            },
            "scale_assumption": ("β fitted per base interval applied linearly "
                                   "over the horizon (Δ_req = n·α + β·OFI_total); "
                                   "impact scale-invariance assumed, not proven"),
        }
