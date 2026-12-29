"""Gate 0 — evidence admission over one frozen snapshot.

Checks source presence/status/scope/echo/age, the declared continuity proxy
(micro.status running + newest open capture_segments watermark fresh),
degraded payloads, and returns bounded evidence gaps. Pure: no I/O.
"""

from __future__ import annotations

from typing import Any

from . import contracts, facts, strategy_v1 as s


def admission(
    snapshot: dict[str, Any], request: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    by_source = {record.get("source"): record for record in snapshot.get("sources", [])}
    read_at_ms = facts.int_value(snapshot.get("read_at_ms"))
    gaps: list[dict[str, Any]] = []
    symbol, venue = request["symbol"], request["venue"]
    if read_at_ms is None:
        gaps.append({"source": "snapshot", "reason": "SOURCE_CLOCK_INVALID", "detail": "read_at_ms missing"})
        return gaps, by_source
    for source in contracts.SOURCE_ORDER:
        record = by_source.get(source)
        if not isinstance(record, dict):
            gaps.append({"source": source, "reason": "EVIDENCE_UNAVAILABLE", "detail": "source missing"})
            continue
        if record.get("status") != "ok":
            code = record.get("reason")
            if code not in contracts.REASON_CODES:
                code = "EVIDENCE_UNAVAILABLE"
            gaps.append({"source": source, "reason": code, "detail": str(record.get("detail") or "")[:120]})
            continue
        payload = record.get("payload")
        if not isinstance(payload, dict):
            gaps.append({"source": source, "reason": "EVIDENCE_MALFORMED", "detail": "payload not object"})
            continue
        if source == "capture_segments":
            if payload.get("symbol") != symbol or payload.get("venue") != venue:
                gaps.append({"source": source, "reason": "SCOPE_MISMATCH", "detail": "row echo mismatch"})
                continue
            if payload.get("state") != "open":
                gaps.append({"source": source, "reason": "CONTINUITY_NOT_ATTESTED", "detail": f"state={payload.get('state')}"})
                continue
            committed = facts.int_value(payload.get("committed_received_ts_ms"))
            if committed is None or facts.int_value(payload.get("committed_update_id")) is None:
                gaps.append({"source": source, "reason": "CONTINUITY_NOT_ATTESTED", "detail": "committed watermark missing"})
                continue
            watermark_age = read_at_ms - committed
            if watermark_age < -s.CLOCK_SKEW_MS or watermark_age > s.MAX_CAPTURE_WATERMARK_AGE_MS:
                gaps.append({"source": source, "reason": "CONTINUITY_NOT_ATTESTED", "detail": f"watermark age_ms={watermark_age}"})
                continue
            continue
        if source == "micro.status":
            if payload.get("symbol") != symbol or payload.get("venue") != venue:
                gaps.append({"source": source, "reason": "SCOPE_MISMATCH", "detail": "echo mismatch"})
                continue
            if payload.get("state") != "running":
                gaps.append({"source": source, "reason": "CONTINUITY_NOT_ATTESTED", "detail": f"state={payload.get('state')}"})
                continue
        computed = facts.int_value(record.get("computed_at_ms"))
        if computed is None:
            gaps.append({"source": source, "reason": "SOURCE_CLOCK_INVALID", "detail": "computed_at_ms missing"})
            continue
        age = read_at_ms - computed
        budget = s.FRESHNESS_BUDGET_MS.get(source, 300_000)
        if age < -s.CLOCK_SKEW_MS or age > budget:
            gaps.append({"source": source, "reason": "SOURCE_STALE", "detail": f"age_ms={age}"})
            continue
        if source == "micro.status":
            continue
        if payload.get("symbol") != symbol:
            gaps.append({"source": source, "reason": "SCOPE_MISMATCH", "detail": "payload symbol mismatch"})
            continue
        if any(
            isinstance(value, str) and value.startswith("[") and value.endswith(" items]")
            for value in payload.values()
        ):
            gaps.append({"source": source, "reason": "EVIDENCE_DEGRADED", "detail": "withheld array in selected evidence"})
            continue
        if payload.get("status") != "healthy":
            gaps.append({"source": source, "reason": "EVIDENCE_DEGRADED", "detail": f"status={payload.get('status')}"})
            continue
        missing_inputs = payload.get("missing_inputs")
        if missing_inputs not in (None, []) and missing_inputs != ():
            gaps.append({"source": source, "reason": "EVIDENCE_DEGRADED", "detail": "missing_inputs non-empty"})
            continue
    return gaps, by_source
