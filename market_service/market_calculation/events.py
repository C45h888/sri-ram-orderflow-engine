"""Coverage-qualified detectors over the frozen best-quote fixture only."""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import ClassVar

from market_service.microstructure import events as detectors
from market_service.microstructure.contracts import OrderBookEvent
from market_service.microstructure.flow_comparison import COMPARISON_VERSION, compare_flow_responses
from market_service.microstructure.target_replay import MAX_EVENT_GAP_MS
from market_service.runtime.horizons import NATIVE_HORIZONS_MS

from .contracts import ScopedRequest, choice, decimal_text, integer, request_fields
from .frame import ARITHMETIC
from .operation import Operation, RunContext, failed, insufficient

ABSORPTION_METHOD = "absorption-closed-bbo-v2"
WALL_METHOD = "wall-observed-bbo-v2"
FLOW_METHOD = "signed-quote-response-covered-v2"

DEFAULT_LOOKBACK_SECONDS = 300
MAX_LOOKBACK_SECONDS = 3_600
MAX_EVENT_DETAILS = 12
# The absorption primitive scans suffixes quadratically. The other two scans
# use disjoint runs/windows and can admit the full bounded frame.
ABSORPTION_MAX_ROWS = 2_048
LINEAR_MAX_ROWS = 50_000

_ABSORPTION_WINDOW_MS = int(detectors.ABSORPTION_PARAMS["W_ms"])
_WALL_MIN_PERSISTENCE_MS = int(detectors.WALL_PARAMS["P_min_ms"])
_WALL_EVIDENCE_CAP_MS = 3 * _WALL_MIN_PERSISTENCE_MS
_WALL_MIN_QTY = Decimal(detectors.WALL_PARAMS["Q_min"])
_WALL_MAX_DISTANCE_BPS = Decimal(detectors.WALL_PARAMS["D_max_bps"])

# The classifier's legacy selection/small-sample thresholds, pinned for this
# method alongside the additional endpoint admission policy.
_MIN_DEPTH_FRACTION = Decimal("0.5")
_MIN_ELIGIBLE_IMPULSES = 5
_MAX_ENDPOINT_DELAY_MS = {"1s": 250, "5s": 1_000, "30s": 2_000, "60s": 5_000}


@dataclass(frozen=True, slots=True)
class AbsorptionEventsRequest(ScopedRequest):
    operation: ClassVar[str] = "absorption_events"
    lookback_seconds: int = DEFAULT_LOOKBACK_SECONDS


@dataclass(frozen=True, slots=True)
class WallEventsRequest(ScopedRequest):
    operation: ClassVar[str] = "wall_events"
    lookback_seconds: int = DEFAULT_LOOKBACK_SECONDS


@dataclass(frozen=True, slots=True)
class FlowResponseComparisonRequest(ScopedRequest):
    operation: ClassVar[str] = "flow_response_comparison"
    horizon: str
    lookback_seconds: int = DEFAULT_LOOKBACK_SECONDS


def _lookback(fields: dict) -> int:
    return integer(fields, "lookback_seconds", default=DEFAULT_LOOKBACK_SECONDS,
                   minimum=1, maximum=MAX_LOOKBACK_SECONDS)


def _parse_absorption(fields: dict) -> AbsorptionEventsRequest:
    scope = request_fields(fields, optional=("lookback_seconds",))
    return AbsorptionEventsRequest(scope, _lookback(fields))


def _parse_walls(fields: dict) -> WallEventsRequest:
    scope = request_fields(fields, optional=("lookback_seconds",))
    return WallEventsRequest(scope, _lookback(fields))


def _parse_flow(fields: dict) -> FlowResponseComparisonRequest:
    scope = request_fields(fields, required=("horizon",), optional=("lookback_seconds",))
    return FlowResponseComparisonRequest(scope, choice(fields, "horizon", tuple(NATIVE_HORIZONS_MS)),
                                         _lookback(fields))


@dataclass(frozen=True, slots=True)
class _Segment:
    events: list[OrderBookEvent]
    stamps: list[int]
    ends_at_discontinuity: bool


def _blocked_intervals(spans: list[dict]) -> tuple[list[int], list[int]]:
    """Union the half-open exclusions for a bounded interval query per row."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted((span["start_ts_ms"], span["end_ts_ms"])
                             for span in spans if span.get("quality") != "exact_feed"):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [start for start, _ in merged], [end for _, end in merged]


def _exact_segments(ctx: RunContext, lookback_seconds: int) -> tuple[list[_Segment], dict]:
    """No transition may borrow a pre-quote or bridge an excluded time span."""
    width_ms = lookback_seconds * 1_000
    requested_start = ctx.as_of_ms - width_ms
    left_bound = max(requested_start, ctx.frame.start_ms)
    rows = ctx.window(width_ms)
    block_starts, block_ends = _blocked_intervals(ctx.spans)

    def intersects(left: int, right: int) -> bool:
        index = bisect_right(block_ends, left)
        return index < len(block_starts) and block_starts[index] <= right

    segments: list[_Segment] = []
    active: list[OrderBookEvent] = []

    def close(*, discontinuity: bool) -> None:
        if active:
            segments.append(_Segment(active.copy(), [row.current.exchange_ts_ms for row in active],
                                     discontinuity))
            active.clear()

    excluded = dict(non_exact=0, left_boundary=0, transition_discontinuity=0)
    last_non_exact_ts = -1
    last_row: OrderBookEvent | None = None
    for row in rows:
        pre = row.previous.exchange_ts_ms
        ts = row.current.exchange_ts_ms
        prior = last_row.current if last_row else None
        last_row = row
        if row.source_quality != "exact_feed":
            reason = "non_exact"
            last_non_exact_ts = ts
        elif pre < left_bound:
            reason = "left_boundary"
        elif (pre <= last_non_exact_ts or ts - pre >= MAX_EVENT_GAP_MS or intersects(pre, ts)
              or prior is not None and (pre < prior.exchange_ts_ms
                                        or row.previous.update_id < prior.update_id
                                        or (row.previous.update_id == prior.update_id
                                            and pre != prior.exchange_ts_ms))):
            reason = "transition_discontinuity"
        else:
            reason = None
        if reason:
            excluded[reason] += 1
            close(discontinuity=True)
            continue
        if active and intersects(active[-1].current.exchange_ts_ms, ts):
            # In sparse BBO tape the embedded previous quote can be newer
            # than the preceding recorded row, with a gap between them.
            close(discontinuity=True)
        active.append(row)
    close(discontinuity=False)

    excluded_rows = sum(excluded.values())
    coverage = {
        "requested_start_ms": requested_start,
        "requested_end_ms": ctx.as_of_ms,
        "max_transition_gap_ms_exclusive": MAX_EVENT_GAP_MS,
        "input_rows": len(rows),
        "excluded_input_rows": excluded_rows,
        "excluded_input_rows_by_reason": excluded,
        "exact_input_rows": len(rows) - excluded_rows,
        "exact_segment_count": len(segments),
        "first_observed_exact_quote_ms": segments[0].events[0].previous.exchange_ts_ms if segments else None,
        "last_observed_exact_quote_ms": segments[-1].stamps[-1] if segments else None,
        "observed_exact_duration_ms": sum(segment.stamps[-1] - segment.events[0].previous.exchange_ts_ms
                                          for segment in segments),
    }
    ctx.coverage["event_window"] = coverage
    return segments, coverage


def _closed_anchor_coverage(segments: list[_Segment], width_ms: int, coverage: dict) -> int:
    eligible = 0
    unclosed = dict(discontinuity=0, open_right_boundary=0)
    for segment in segments:
        closed = bisect_right(segment.stamps, segment.stamps[-1] - width_ms)
        eligible += closed
        reason = "discontinuity" if segment.ends_at_discontinuity else "open_right_boundary"
        unclosed[reason] += len(segment.stamps) - closed
    coverage.update(eligibility_window_ms=width_ms, eligible_anchors=eligible,
                    excluded_unclosed_anchors=sum(unclosed.values()),
                    excluded_unclosed_anchors_by_reason=unclosed)
    if eligible == 0:
        raise insufficient("insufficient_exact_event_windows", eligibility_window_ms=width_ms,
                           eligible_anchors=0)
    return eligible


def _event_ref(method: str, anchor: OrderBookEvent, stop: OrderBookEvent) -> dict:
    start, end = anchor.current, stop.current
    return {
        "event_id": f"{method}:{start.symbol}:{start.venue}:{start.exchange_ts_ms}:{start.update_id}",
        "start_ts_ms": start.exchange_ts_ms,
        "start_update_id": start.update_id,
        "observed_end_ts_ms": end.exchange_ts_ms,
        "observed_end_update_id": end.update_id,
    }


def _detail_counts(total: int, returned: int) -> dict:
    return {
        "total": total,
        "returned": returned,
        "limit": MAX_EVENT_DETAILS,
        "capped": returned < total,
        "selection": "earliest_start_ts_ms_then_update_id",
    }


def _absorption_anchor(segment: _Segment, label: detectors.AbsorptionEvent, lo: int) -> int:
    """Recover the precise update in a timestamp tie from the v1 detector's digest.

    The v1 digest incorporates a relative index and is not our wire event ID.
    """
    hi = bisect_right(segment.stamps, label.ts_ms, lo=lo)
    if hi == lo + 1:
        return lo
    for i in range(lo, hi):
        if label.input_hash == detectors._h({
            "a": label.symbol, "v": label.venue, "t": label.ts_ms,
            "ver": label.detector_version, "i": i,
        }):
            return i
    raise failed("absorption_anchor_unresolved")


def _run_absorption(request: AbsorptionEventsRequest, ctx: RunContext) -> dict:
    segments, coverage = _exact_segments(ctx, request.lookback_seconds)
    eligible = _closed_anchor_coverage(segments, _ABSORPTION_WINDOW_MS, coverage)
    total = 0
    details = []
    with localcontext(ARITHMETIC):
        for segment in segments:
            last_closed_start = segment.stamps[-1] - _ABSORPTION_WINDOW_MS
            if segment.stamps[0] > last_closed_start:
                continue
            signals, _ = detectors.detect_absorption(
                segment.events, symbol=request.scope.symbol, venue=request.scope.venue,
                tick_size=ctx.frame.tick.size,
            )
            # v1 deduplication is earliest-first, so a trailing, unclosed
            # candidate never suppresses a closed candidate before it.
            for signal in signals:
                if signal.ts_ms > last_closed_start:
                    break
                total += 1
                if len(details) == MAX_EVENT_DETAILS:
                    continue
                begin = bisect_left(segment.stamps, signal.ts_ms)
                anchor = segment.events[_absorption_anchor(segment, signal, begin)]
                nominal_end = signal.ts_ms + _ABSORPTION_WINDOW_MS
                witness = segment.events[bisect_left(segment.stamps, nominal_end)].current
                stop = segment.events[bisect_right(segment.stamps, nominal_end) - 1]
                details.append({
                    **_event_ref(ABSORPTION_METHOD, anchor, stop),
                    "window_end_ts_ms": nominal_end,
                    "coverage_witness_ts_ms": witness.exchange_ts_ms,
                    "coverage_witness_update_id": witness.update_id,
                    "side": signal.side,
                    "price": decimal_text(Decimal(signal.price)),
                    "signed_bbo_ofi_quantity": decimal_text(Decimal(signal.agg_flow_against)),
                    "bid_size_increase_count": signal.replenish_count,
                    "pre_anchor_mid_change_ticks": (decimal_text(Decimal(signal.price_response_ticks))
                                                    if signal.price_response_ticks is not None else None),
                })
    return {
        "semantics": "bid_only_quote_absorption_pattern_not_trades",
        "detector_version": detectors.ABSORPTION_VERSION,
        "quantity_unit": "base_quantity",
        "parameters": {
            "window_ms": _ABSORPTION_WINDOW_MS,
            "min_bid_size_increases": detectors.ABSORPTION_PARAMS["K_replenish"],
            "max_adverse_ticks": detectors.ABSORPTION_PARAMS["max_adverse_ticks"],
            "required_signed_bbo_ofi": "negative",
            "dedup_spacing_ms_within_segment": 2 * _ABSORPTION_WINDOW_MS,
        },
        "eligible_anchors": eligible,
        "event_count": total,
        "details": _detail_counts(total, len(details)),
        "events": details,
    }


def _qualifying_bid(row: OrderBookEvent) -> Decimal | None:
    quote = row.current
    if quote.bid_qty < _WALL_MIN_QTY:
        return None
    mid = (quote.bid_price + quote.ask_price) / 2
    distance_bps = (mid - quote.bid_price) / mid * 10_000
    return quote.bid_price if distance_bps <= _WALL_MAX_DISTANCE_BPS else None


def _run_walls(request: WallEventsRequest, ctx: RunContext) -> dict:
    segments, coverage = _exact_segments(ctx, request.lookback_seconds)
    eligible = _closed_anchor_coverage(segments, _WALL_MIN_PERSISTENCE_MS, coverage)
    total = runs = 0
    details = []
    with localcontext(ARITHMETIC):
        for segment in segments:
            rows, stamps = segment.events, segment.stamps
            levels = [_qualifying_bid(row) for row in rows]
            i = 0
            while i < len(rows):
                bid = levels[i]
                if bid is None:
                    i += 1
                    continue
                start = i
                i += 1
                while i < len(rows) and levels[i] == bid:
                    i += 1
                runs += 1
                # The v1 detector can carry a price through a BBO departure.
                # Give it only uninterrupted same-price, qualifying BBO rows.
                if stamps[i - 1] - stamps[start] < _WALL_MIN_PERSISTENCE_MS:
                    continue
                capped_end = bisect_right(stamps, stamps[start] + _WALL_EVIDENCE_CAP_MS,
                                          lo=start + 1, hi=i)
                evidence = rows[start:capped_end]
                walls, _ = detectors.detect_walls(evidence, symbol=request.scope.symbol,
                                                  venue=request.scope.venue,
                                                  tick_size=ctx.frame.tick.size)
                if len(walls) != 1:
                    raise failed("wall_detector_disagreement")
                total += 1
                if len(details) == MAX_EVENT_DETAILS:
                    continue
                wall = walls[0]
                first, last = evidence[0], evidence[-1]
                q0, q1 = first.current, last.current
                mid_change = (q1.bid_price + q1.ask_price - q0.bid_price - q0.ask_price) / 2
                if capped_end < i:
                    end_reason = "evidence_cap"
                elif i < len(rows):
                    end_reason = "next_quote_breaks_run"
                else:
                    end_reason = "discontinuity" if segment.ends_at_discontinuity else "open_right_boundary"
                details.append({
                    **_event_ref(WALL_METHOD, first, last),
                    "side": wall.side,
                    "price": decimal_text(Decimal(wall.price)),
                    "initial_displayed_quantity": decimal_text(Decimal(wall.size)),
                    "minimum_displayed_quantity": decimal_text(min(row.current.bid_qty for row in evidence)),
                    "initial_distance_bps": decimal_text(Decimal(wall.distance_bps)),
                    "observed_persistence_ms": wall.persistence_ms,
                    "signed_bbo_ofi_quantity": decimal_text(Decimal(wall.flow_interaction)),
                    "mid_change_ticks": decimal_text(mid_change / ctx.frame.tick.size),
                    "end_reason": end_reason,
                })
    coverage["qualifying_bid_runs"] = runs
    return {
        "semantics": "persistent_displayed_best_bid_not_l2_or_wall_analysis",
        "detector_version": detectors.WALL_VERSION,
        "quantity_unit": "base_quantity",
        "parameters": {
            "min_displayed_quantity": decimal_text(_WALL_MIN_QTY),
            "max_distance_bps": decimal_text(_WALL_MAX_DISTANCE_BPS),
            "min_persistence_ms": _WALL_MIN_PERSISTENCE_MS,
            "evidence_cap_ms": _WALL_EVIDENCE_CAP_MS,
        },
        "eligible_anchors": eligible,
        "event_count": total,
        "details": _detail_counts(total, len(details)),
        "events": details,
    }


def _is_impulse(row: OrderBookEvent) -> bool:
    depth = (row.previous.bid_qty + row.previous.ask_qty) / 2
    return depth > 0 and row.contribution != 0 and abs(row.contribution) >= depth * _MIN_DEPTH_FRACTION


def _run_flow(request: FlowResponseComparisonRequest, ctx: RunContext) -> dict:
    segments, coverage = _exact_segments(ctx, request.lookback_seconds)
    horizon_ms = NATIVE_HORIZONS_MS[request.horizon]
    delay_ms = _MAX_ENDPOINT_DELAY_MS[request.horizon]
    response_counts = dict(continuation_like=0, absorption_like=0, mixed_or_neither=0)
    exclusions = dict(discontinuity=0, open_horizon=0, late_coverage_quote=0,
                      missing_response_quote=0, stale_response_quote=0)
    eligible = candidates = overlapping = 0
    with localcontext(ARITHMETIC):
        for segment in segments:
            rows, stamps = segment.events, segment.stamps
            censored = []
            this_eligible = this_candidates = 0
            i = 0
            while i < len(rows):
                if not _is_impulse(rows[i]):
                    i += 1
                    continue
                this_candidates += 1
                ts = stamps[i]
                end = ts + horizon_ms
                # Even a censored candidate reserves its non-overlapping
                # response window within this segment, matching the primitive.
                j = bisect_right(stamps, end, lo=i + 1)
                overlapping += sum(_is_impulse(rows[k]) for k in range(i + 1, j))
                witness = bisect_left(stamps, end, lo=i + 1)
                if witness == len(rows):
                    reason = "discontinuity" if segment.ends_at_discontinuity else "open_horizon"
                elif stamps[witness] - end > delay_ms:
                    reason = "late_coverage_quote"
                elif j == i + 1:
                    reason = "missing_response_quote"
                elif end - stamps[j - 1] > delay_ms:
                    reason = "stale_response_quote"
                else:
                    reason = None
                if reason:
                    exclusions[reason] += 1
                    censored.append({"start_ts_ms": ts, "end_ts_ms": ts + 1, "quality": "censored"})
                else:
                    this_eligible += 1
                i = j
            if not this_candidates:
                continue
            # The masks reject whole disjoint candidate windows, not the
            # response math. No masked timestamp can overlap another window.
            raw = compare_flow_responses(rows, horizon_ms=horizon_ms, degraded_spans=censored,
                                         tick_size=ctx.frame.tick.size)
            if (raw["eligible_impulses"] != this_eligible
                    or raw["excluded_impulses"] != this_candidates - this_eligible):
                raise failed("flow_detector_disagreement")
            eligible += this_eligible
            candidates += this_candidates
            for name in response_counts:
                response_counts[name] += raw[name]

    coverage.update(impulse_candidates=candidates, skipped_overlapping_impulses=overlapping,
                    eligible_impulses=eligible, excluded_impulses=candidates - eligible,
                    excluded_impulses_by_reason=exclusions)
    if eligible < _MIN_ELIGIBLE_IMPULSES:
        raise insufficient("insufficient_eligible_impulses", eligible_impulses=eligible,
                           minimum_eligible_impulses=_MIN_ELIGIBLE_IMPULSES)
    return {
        "semantics": "descriptive_native_bbo_responses_not_inference_or_trade_classification",
        "detector_version": COMPARISON_VERSION,
        "horizon": request.horizon,
        "horizon_ms": horizon_ms,
        "endpoint_policy": "last_quote_at_or_before_with_same_segment_quote_at_or_after",
        "max_endpoint_delay_ms": delay_ms,
        "impulse_selection": "earliest_nonoverlapping_candidate_per_exact_segment",
        "min_impulse_pre_update_mean_depth_fraction": decimal_text(_MIN_DEPTH_FRACTION),
        "min_absorption_size_increase_count": 2,
        "continuation_mid_response_ticks_exclusive_min": "1",
        "absorption_absolute_mid_response_ticks_inclusive_max": "1",
        "min_eligible_impulses": _MIN_ELIGIBLE_IMPULSES,
        "impulse_candidates": candidates,
        "eligible_impulses": eligible,
        "excluded_impulses": candidates - eligible,
        "response_denominator": eligible,
        **response_counts,
    }


OPERATIONS: tuple[Operation, ...] = (
    Operation(AbsorptionEventsRequest, _parse_absorption, _run_absorption, ABSORPTION_METHOD,
              max_rows=ABSORPTION_MAX_ROWS),
    Operation(WallEventsRequest, _parse_walls, _run_walls, WALL_METHOD, max_rows=LINEAR_MAX_ROWS),
    Operation(FlowResponseComparisonRequest, _parse_flow, _run_flow, FLOW_METHOD,
              max_rows=LINEAR_MAX_ROWS),
)
