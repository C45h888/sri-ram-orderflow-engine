"""Empirical OFI exceedance on closed, contiguous base intervals.

The published Decimal flow requirement is the inclusive comparison boundary.
Multiplying a window back by a rounded coefficient can lose equality, for
example when three units of flow are required at a slope of one third.
"""

from __future__ import annotations

from collections import deque
from decimal import Decimal, Inexact, localcontext

from .contracts import OFIInterval
from .fitting_common import ARITHMETIC, MAX_SCENARIO_INTERVALS, _scenario_required_ofi

METHOD_VERSION = "ofi-exceedance-v3"


def rolling_ofi(
    intervals: list[OFIInterval], *, horizon_intervals: int, interval_ms: int,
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
