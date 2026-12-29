"""Statistics over the latest contiguous run of completed OFI intervals.

Rows come from the bounded micro.ofi stream. A gap, wrong duration or bad
quality ends a run. Never label an older run with the newest row's watermark.
Depth and quote changes are independent measurements. Only observations
from the same row can contribute to their joint statistics with flow.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from market_service.microstructure.fitting_common import ARITHMETIC, paired_correlation

WINDOW_BUCKETS: tuple[int, ...] = (1, 3, 6, 12, 30, 60, 120)


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _stamp(value: Any) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 19:
        value = int(value)
    return value if type(value) is int and value >= 0 else None


@dataclass(frozen=True, slots=True)
class _Sample:
    end: int
    flow: float | None
    depth: Decimal | None
    move: float | None


def _sample(row: dict, end: int) -> _Sample:
    start_mid = _num(row.get("mid_start"))
    end_mid = _num(row.get("mid_end"))
    change = None
    if start_mid is not None and end_mid is not None:
        with localcontext(ARITHMETIC):
            change = _num(Decimal(str(row["mid_end"])) - Decimal(str(row["mid_start"])))
    depth = row.get("average_depth")
    depth = Decimal(str(depth)) if _num(depth) is not None else None
    return _Sample(end, _num(row.get("ofi")), depth if depth is not None and depth >= 0 else None, change)


def _eligible(row: dict) -> bool:
    # The original unversioned, preselected row form lacks capture metadata.
    # Persisted OFIInterval documents must explicitly establish eligibility.
    if "quality" in row or "schema_version" in row or "event_count" in row:
        if row.get("quality") != "exact_feed":
            return False
    if "event_count" in row or "schema_version" in row:
        if type(row.get("event_count")) is not int or row["event_count"] <= 0:
            return False
    return True


def _latest_run(
    rows: Iterable[dict[str, Any]], interval_seconds: float | None,
) -> tuple[list[_Sample], int] | None:
    ordered = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        start, end = _stamp(row.get("start_ts_ms")), _stamp(row.get("end_ts_ms"))
        if start is None or end is None or start >= end:
            return None
        ordered.append((start, end, row))
    if not ordered:
        return None
    ordered.sort(key=lambda item: item[0])
    first, last, newest = ordered[-1]
    width = last - first
    if interval_seconds is not None:
        seconds = _num(interval_seconds)
        if seconds is None or seconds != width / 1000:
            return None
    samples = []
    previous = None
    for start, end, row in ordered:
        if any(row.get(k) != newest.get(k) for k in ("symbol", "venue", "depth_estimator", "schema_version")):
            return None
        if previous is not None and start < previous:
            return None  # Overlapping or duplicate observations.
        if start != previous:
            samples.clear()
        previous = end
        if end - start != width or not _eligible(row):
            samples.clear()
            continue
        samples.append(_sample(row, end))
    return (samples, width) if samples else None


def _windows(flows: list[float], width: int) -> list[dict]:
    windows = []
    for buckets in WINDOW_BUCKETS:
        if buckets > len(flows):
            break
        part = flows[-buckets:]
        windows.append({
            "buckets": buckets, "seconds": round(buckets * width / 1000),
            "sum": math.fsum(part), "mean": statistics.fmean(part),
            "median": statistics.median(part),
            "positive": sum(v > 0 for v in part), "negative": sum(v < 0 for v in part),
        })
    return windows


def _correlation(samples: list[_Sample]) -> float | None:
    pairs = [(s.flow, s.move) for s in samples if s.flow is not None and s.move is not None]
    if len(pairs) < 3:
        return None
    return paired_correlation([row[0] for row in pairs], [row[1] for row in pairs])


def ofi_windows(
    rows: Iterable[dict[str, Any]], *, interval_seconds: float | None = None,
) -> dict[str, Any] | None:
    """Describe completed intervals, returning None on an unusable latest run.

    The latest duration is measured from timestamps and must match an explicit
    interval. Trailing sums require every flow through the latest interval.
    A zero flow is measured, but has neither positive nor negative sign.
    """
    run = _latest_run(rows or (), interval_seconds)
    if run is None:
        return None
    samples, width = run
    depths = [s.depth for s in samples if s.depth is not None]
    flows = []
    flips = 0
    for sample in samples:
        if sample.flow is None:
            flows.clear()
            continue
        if flows and (flows[-1] < 0 < sample.flow or flows[-1] > 0 > sample.flow):
            flips += 1
        flows.append(sample.flow)
    if not flows and samples[-1].depth is None:
        return None

    with localcontext(ARITHMETIC):
        median = statistics.median(depths) if depths else None
        spikes = []
        if median is not None and median > 0:
            threshold = Decimal("1.5") * median
            spikes = [
                {"ts": s.end, "depth": float(s.depth), "ratio": float(s.depth / median),
                 "ofi": s.flow, "mid_move": s.move}
                for s in samples if s.depth is not None and s.depth >= threshold
            ]
    return {
        "count": len(samples), "interval_s": width / 1000,
        "span_s": round(len(samples) * width / 1000),
        "windows": _windows(flows, width), "flips": flips,
        "corr": _correlation(samples),
        "depth_median": _num(median),
        "depth_mean": statistics.fmean(depths) if depths else None,
        "depth_max": _num(max(depths, default=None)), "depth_min": _num(min(depths, default=None)),
        "spikes": spikes, "last": flows[-12:],
    }
