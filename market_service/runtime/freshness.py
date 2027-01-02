"""Fail-closed freshness checks for live snapshot admission.

The exchange-event clock is compared to the host clock at snapshot read time.
Historical data remains readable and scoreable offline; it simply cannot
power a new live admission when the capture is stopped or stale.
"""
from __future__ import annotations

from typing import Any


def live_gate_enabled(settings: Any) -> bool:
    return bool(getattr(settings, "micro_live_gate", False))


def _event_fields(event: Any) -> tuple[int | None, str | None]:
    if event is None:
        return None, None
    if isinstance(event, dict):
        current = event.get("current")
        raw_ts = (current or {}).get("exchange_ts_ms") if isinstance(current, dict) else None
        quality = event.get("source_quality", "exact_feed")
    else:
        raw_ts = getattr(getattr(event, "current", None), "exchange_ts_ms", None)
        quality = getattr(event, "source_quality", "exact_feed")
    try:
        ts = int(raw_ts) if raw_ts is not None else None
    except (TypeError, ValueError, OverflowError):
        ts = None
    return ts, str(quality) if quality is not None else None


def evaluate_freshness(
    snapshot: dict[str, Any] | None,
    *,
    now_ms: int,
    quote_max_age_ms: int,
    status_max_age_ms: int,
) -> dict[str, Any] | None:
    """Return a structured refusal for an unusable live snapshot, else None."""
    if not isinstance(snapshot, dict) or not snapshot:
        return {"reason": "market_data_unavailable", "message": "no frozen capture snapshot"}
    status = snapshot.get("status")
    if not isinstance(status, dict) or not status:
        return {"reason": "capture_status_unavailable", "message": "capture status is missing"}
    state = str(status.get("state") or "unknown").lower()
    if state != "running":
        return {"reason": "capture_not_running", "state": state,
                "message": f"microstructure capture state is {state!r}, not 'running'"}
    try:
        status_ts = int(status.get("updated_at_ms"))
    except (TypeError, ValueError, OverflowError):
        return {"reason": "capture_status_timestamp_invalid"}
    status_age = now_ms - status_ts
    if status_age < -1_000:
        return {"reason": "capture_status_clock_skew", "age_ms": status_age}
    if status_age > status_max_age_ms:
        return {"reason": "capture_status_stale", "age_ms": status_age,
                "max_age_ms": status_max_age_ms}
    if snapshot.get("active_gap"):
        return {"reason": "capture_gap_open", "message": "capture pause/recovery is still open"}
    latest = snapshot.get("latest_event")
    if latest is None:
        return {"reason": "market_data_unavailable", "message": "no captured quote in snapshot"}
    event_ts, quality = _event_fields(latest)
    if event_ts is None:
        return {"reason": "quote_timestamp_invalid"}
    if quality != "exact_feed":
        return {"reason": "quote_degraded", "quality": quality}
    quote_age = now_ms - event_ts
    if quote_age < -1_000:
        return {"reason": "quote_clock_skew", "age_ms": quote_age}
    if quote_age > quote_max_age_ms:
        return {"reason": "quote_stale", "age_ms": quote_age,
                "max_age_ms": quote_max_age_ms}
    return None
