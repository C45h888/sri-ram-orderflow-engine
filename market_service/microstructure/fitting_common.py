"""Shared statistical primitives for deterministic microstructure inference.

Authority: pure computation — no I/O, no exchange access, no LLM. All
arithmetic is ``Decimal`` under a fixed precision context; SHA-256 digests
guarantee reproducibility.

This module is the shared foundation for Route A, Route B, Route C, and
the composer. It holds replay, hashing, and general math utilities that
do not belong to any single inference route.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from decimal import Context, Decimal, localcontext
from typing import Any

from .contracts import FIT_MODEL_VERSION, OFIInterval, OrderBookEvent
from .ofi import DEPTH_ESTIMATOR, _event_depth

# ---------------------------------------------------------------------------
# Frozen quality gates — also used by Route A, Route B, and scenario eval.
# ---------------------------------------------------------------------------

MIN_OBSERVATIONS = 30
MIN_DEPTH_BLOCKS = 3
PRECISION = 50
# Use via localcontext so a caller's rounding mode cannot change a replay.
ARITHMETIC = Context(prec=PRECISION)

# Scenario evaluation — the interaction-plane question "can price hit X?".
# The fitted model supplies the REQUIREMENT (required horizon flow); the
# tape supplies the PROBABILITY (empirical exceedance over horizon-length
# OFI sums). Horizons live where the question lives (15m/1h/4h).
# Phase S-2 (docs/STATE_CHARTER_SPEC.md): this resolves to the tree-wide
# charter owner by IDENTITY — runtime/horizons.LONG_HORIZONS_SECONDS.
from market_service.runtime.horizons import LONG_HORIZONS_SECONDS
SCENARIO_HORIZONS = LONG_HORIZONS_SECONDS
MIN_SCENARIO_WINDOWS = 30
MAX_SCENARIO_INTERVALS = 50_000
_BETA_ZERO_EPS = Decimal("1e-18")


# ---------------------------------------------------------------------------
# Hashing & identity
# ---------------------------------------------------------------------------


def input_hash(intervals: list[OFIInterval], config: dict[str, Any]) -> str:
    """SHA-256 over canonical interval bytes + configuration.

    Identical fixture bytes, configuration, and model version yield an
    identical hash — the reproducibility guarantee required before any fit
    may be labelled ``validated``.
    """
    payload = {
        "intervals": [interval.to_dict() for interval in intervals],
        "config": config,
        "model_version": FIT_MODEL_VERSION,
        "depth_estimator": DEPTH_ESTIMATOR,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _fit_id(kind: str, digest: str) -> str:
    return f"{kind}-{digest[:16]}"


# ---------------------------------------------------------------------------
# Deterministic replay — reconstruct typed objects from persisted bytes.
# ---------------------------------------------------------------------------


def replay_events_from_payloads(
    event_payloads: list[dict[str, Any]],
) -> tuple[list[OrderBookEvent], int]:
    """Rebuild typed OrderBookEvent objects from persisted transport dicts.

    Entries that fail to decode are skipped and counted, never fabricated.
    The result is ordered as stored; callers that need sequence-verified
    reconstruction should run the reconstructor instead.
    """
    events: list[OrderBookEvent] = []
    dropped = 0
    for payload in event_payloads:
        try:
            events.append(OrderBookEvent.from_dict(payload))
        except (KeyError, ValueError, TypeError, ArithmeticError):
            dropped += 1
    return events, dropped


def _degraded_ranges(spans: list[dict[str, Any]] | None) -> list[tuple[int, int]]:
    """Sorted half-open outage ranges on the exchange's millisecond clock.

    The discontinuity backstop describes a hole *between* observed quotes.
    Do not retroactively invalidate its left quote when the right one arrives.
    Capture-state spans instead start at the first known bad instant.
    """
    ranges: list[tuple[int, int]] = []
    for span in spans or ():
        if span.get("quality") == "exact_feed":
            continue
        try:
            start, end = int(span["start_ts_ms"]), int(span["end_ts_ms"])
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ValueError("invalid degraded span timestamps") from exc
        if end < start:
            raise ValueError("degraded span ends before it starts")
        if span.get("quality") == "tape_discontinuity":
            start += 1
        if start < end:
            ranges.append((start, end))
    return sorted(ranges)


def replay_intervals(
    events: list[OrderBookEvent], *, interval_ms: int,
    degraded_spans: list[dict[str, Any]] | None = None,
) -> list[OFIInterval]:
    """Re-aggregate events, keeping the full time grid and explicit quality.

    Score only ``exact_feed``. Partial edges, empty intervals and every
    bucket intersecting an outage stay in place so rolling windows cannot
    silently join observations across a hole.
    """
    from .ofi import OFIAggregator  # avoid circular on module init

    aggregator = OFIAggregator(interval_ms)
    ranges = _degraded_ranges(degraded_spans)
    closed: list[OFIInterval] = []
    for event in sorted(events, key=lambda e: e.current.exchange_ts_ms):
        closed.extend(aggregator.add(event))
    tail = aggregator.flush()
    if tail is not None:
        closed.append(tail)
    span = 0
    for index, interval in enumerate(closed):
        while span < len(ranges) and ranges[span][1] <= interval.start_ts_ms:
            span += 1
        if span == len(ranges):
            break
        if interval.event_count and ranges[span][0] < interval.end_ts_ms:
            closed[index] = replace(interval, quality="sequence_gap")
    return closed


def replay_interval_prefixes(
    events: list[OrderBookEvent], *, interval_ms: int,
    degraded_spans: list[dict[str, Any]] | None = None,
) -> list[tuple[Decimal, Decimal] | None]:
    """Return each event's as-of (OFI, mean depth) in its aligned interval.

    Accumulate the same transition contributions and best-quote depth samples
    as closed interval replay, starting with the first in-window event of each
    bucket. A degraded source event or outage supplies no sample and resets
    the prefix, even if no event arrived inside the outage. The next exact
    event starts a new prefix even within the same bucket.
    Later exchange timestamps never enter an earlier feature; ties are processed
    in tape order. Results are aligned to the original event order.
    """
    if interval_ms <= 0:
        raise ValueError("interval_ms must be positive")
    zero = Decimal(0)
    prefixes: list[tuple[Decimal, Decimal] | None] = [None] * len(events)
    current_bucket: int | None = None
    ofi = depth_sum = zero
    count = 0
    ranges = _degraded_ranges(degraded_spans)
    span = 0
    ordered = sorted(enumerate(events), key=lambda item: item[1].current.exchange_ts_ms)
    for index, event in ordered:
        ts = event.current.exchange_ts_ms
        bucket = ts // interval_ms
        crossed_gap = False
        while span < len(ranges) and ranges[span][1] <= ts:
            crossed_gap = True
            span += 1
        in_gap = span < len(ranges) and ranges[span][0] <= ts
        exact = event.source_quality == "exact_feed" and not in_gap
        if bucket != current_bucket or crossed_gap or not exact:
            current_bucket = bucket
            ofi = depth_sum = zero
            count = 0
        if not exact:
            continue
        ofi += event.contribution
        depth_sum += _event_depth(event)
        count += 1
        prefixes[index] = (ofi, depth_sum / Decimal(count))
    return prefixes


def reconstruct_events(
    snapshot: dict[str, Any], delta_payloads: list[dict[str, Any]], *,
    symbol: str, venue: str, received_ts_ms: int = 0,
) -> list[OrderBookEvent]:
    """Full book reconstruction path: apply raw depth deltas in sequence.

    Bootstraps from one REST snapshot, then applies each persisted delta
    through the ``OrderBookReconstructor``. Any sequence gap raises
    ``BookGapError`` — the caller must treat the window as insufficient and
    never bridge a gap with inferred events. This is the strongest replay
    guarantee and is used when the raw delta stream is retained.
    """
    from .contracts import DepthDelta
    from .orderbook import OrderBookReconstructor

    reconstructor = OrderBookReconstructor(symbol, venue)
    cut = reconstructor.bootstrap(snapshot, received_ts_ms=received_ts_ms)
    events: list[OrderBookEvent] = []
    for payload in delta_payloads:
        delta = DepthDelta.from_dict(payload)
        # Stale frames do not consume the splice. The first advancing frame
        # does, even if it moves no best quote and emits no event.
        event = reconstructor.apply(delta, bridging=reconstructor.last_update_id == cut.update_id)
        if event is not None:
            events.append(event)
    return events


# ---------------------------------------------------------------------------
# Format & math utilities
# ---------------------------------------------------------------------------


def _s(value: Decimal) -> str:
    """Fixed-point string for scenario outputs (no exponent form in prompts)."""
    return format(value, "f")


def paired_correlation(left: list[float], right: list[float]) -> float | None:
    """Pearson correlation for paired finite samples with nonzero variance.

    Decimal centering avoids overflow or underflow in the product of the
    squared norms. Caller-owned eligibility determines which rows are paired.
    """
    n = len(left)
    if n < 2 or n != len(right):
        return None
    with localcontext(ARITHMETIC):
        x = [Decimal(str(value)) for value in left]
        y = [Decimal(str(value)) for value in right]
        if not all(v.is_finite() for v in x + y):
            return None
        if min(x) == max(x) or min(y) == max(y):
            return None
        x0, y0 = sum(x) / n, sum(y) / n
        xx = sum((v - x0) ** 2 for v in x)
        yy = sum((v - y0) ** 2 for v in y)
        xy = sum((a - x0) * (b - y0) for a, b in zip(x, y))
        return float(xy / (xx * yy).sqrt())


def _norm_cdf(z: float) -> float:
    """Standard normal CDF without cancellation in the negative tail."""
    from math import erfc, sqrt
    return 0.5 * erfc(-z / sqrt(2.0))


def _scenario_required_ofi(
    delta_req: Decimal, drift: Decimal, beta: Decimal,
) -> Decimal | None:
    """Required total horizon OFI, or None when β is indistinguishable from zero."""
    if abs(beta) < _BETA_ZERO_EPS:
        return None
    try:
        return (delta_req - drift) / beta
    except Exception:
        return None
