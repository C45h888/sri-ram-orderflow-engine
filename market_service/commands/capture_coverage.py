"""Operator-only Stage 2C continuity report. Retention is not proof of coverage."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from typing import Any

import asyncpg

from market_service.microstructure.target_replay import MAX_EVENT_GAP_MS
from market_service.microstructure.continuity import (
    CONTINUITY_POLICY_VERSION, DEFAULT_POLICY, verify_continuity,
)
from market_service.runtime.capture_scope import capture_scope, configured_capture_scope
from market_service.runtime.postgres_store import PostgresRuntimeStore
from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.runtime.scope import Scope

MAX_LOOKBACK_MINUTES = 24 * 60
TRANSITION_LIMIT = 512
DURABLE_SAMPLE_LIMIT = 10_000
READ_TIMEOUT_S = 5
# The capture worker publishes a running heartbeat every ~4s. This is an
# operator diagnostic, not the freshness policy of a future live calculator.
STATUS_STALE_MS = 12_000

_TAPE_EDGES = """
SELECT
    (SELECT exchange_ts_ms FROM microstructure_event_tape
     WHERE symbol=$1 AND venue=$2 AND exchange_ts_ms <= $3::bigint
       AND received_ts_ms <= $3 AND captured_at < to_timestamp($3 / 1000.0)
     ORDER BY exchange_ts_ms ASC LIMIT 1) AS oldest_exchange_ms,
    (SELECT exchange_ts_ms FROM microstructure_event_tape
     WHERE symbol=$1 AND venue=$2 AND exchange_ts_ms <= $3
       AND received_ts_ms <= $3 AND captured_at < to_timestamp($3 / 1000.0)
     ORDER BY exchange_ts_ms DESC LIMIT 1) AS newest_exchange_ms
"""
_TAPE_SAMPLE = """
SELECT exchange_ts_ms, received_ts_ms, payload->>'source_quality' AS quality
FROM microstructure_event_tape
WHERE symbol=$1 AND venue=$2 AND exchange_ts_ms < $3::bigint
  AND received_ts_ms <= $3 AND captured_at < to_timestamp($3 / 1000.0)
  AND exchange_ts_ms >= $4
ORDER BY exchange_ts_ms DESC, update_id DESC LIMIT $5
"""


def _document(raw: Any) -> dict[str, Any] | None:
    try:
        value = json.loads(raw)
    except (ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def _timestamp(value: Any) -> int | None:
    return value if type(value) is int and value > 0 else None


def _matches(row: dict[str, Any], scope: Scope) -> bool:
    return row.get("symbol") == scope.symbol and row.get("venue") == scope.venue


def _quote_edge(rows: list, scope: Scope, read_at_ms: int) -> dict[str, Any] | None:
    if not rows:
        return None
    cursor, fields = rows[0]
    event = _document(fields.get("payload")) or {}
    quote = event.get("current")
    if isinstance(quote, dict) and _matches(quote, scope):
        exchange = _timestamp(quote.get("exchange_ts_ms"))
        received = _timestamp(quote.get("received_ts_ms"))
        if exchange and received and exchange <= read_at_ms and received <= read_at_ms:
            return {"stream_id": cursor, "exchange_ts_ms": exchange, "received_ts_ms": received}
    return {"stream_id": cursor, "valid": False}


def _summarize_capture(
    scope: Scope, raw_status: Any, transitions: list, *, start_ms: int, read_at_ms: int,
) -> dict[str, Any]:
    findings: list[str] = []
    status = _document(raw_status) or {}
    status_ms = _timestamp(status.get("updated_at_ms")) if _matches(status, scope) else None
    state = status.get("state") if status_ms and isinstance(status.get("state"), str) else None
    if not state:
        findings.append("capture_status_missing" if raw_status is None else "capture_status_invalid")
    elif status_ms > read_at_ms:
        findings.append("capture_status_after_read_cutoff")
    elif state != "running":
        findings.append("capture_not_running")
    elif read_at_ms - status_ms > STATUS_STALE_MS:
        findings.append("capture_status_stale")

    capped = len(transitions) > TRANSITION_LIMIT
    valid = []
    invalid = 0
    for cursor, fields in reversed(transitions[:TRANSITION_LIMIT]):
        row = _document(fields.get("payload")) or {}
        stamp = _timestamp(row.get("updated_at_ms"))
        to_state = row.get("to_state")
        if (not stamp or stamp >= read_at_ms or not _matches(row, scope)
                or not isinstance(to_state, str) or to_state != row.get("state")
                or "from_state" not in row
                or (row["from_state"] is not None and not isinstance(row["from_state"], str))):
            invalid += 1
            continue
        valid.append((cursor, stamp, row["from_state"], to_state))

    # Keep Redis publication order, not wall-clock order. A backward clock
    # jump is evidence against using the retained state chain, not a reorder.
    predecessors = [entry for entry in valid if entry[1] < start_ms]
    predecessor = predecessors[-1] if predecessors else None
    window = [entry for entry in valid if entry[1] >= start_ms]
    if invalid:
        findings.append("transition_invalid_or_outside_cutoff")
    if capped:
        findings.append("transition_read_capped")
    if predecessor is None:
        findings.append("transition_predecessor_missing")
    elif predecessor[3] != "running":
        findings.append("non_running_predecessor_observed")
    if any(entry[3] != "running" for entry in window):
        findings.append("non_running_transition_observed")
    if any(left[1] > right[1] or left[3] != right[2] for left, right in zip(valid, valid[1:])):
        findings.append("retained_transition_chain_inconsistent")
    return {
        "status": {"state": state, "updated_at_ms": status_ms,
                   "age_ms": read_at_ms - status_ms if status_ms is not None else None},
        "transitions": {
            "clock": "capture_observer_ms",
            "sampled": min(len(transitions), TRANSITION_LIMIT),
            "limit": TRANSITION_LIMIT, "capped": capped, "invalid": invalid,
            "in_window": len(window),
            "oldest_sampled_ms": valid[0][1] if valid else None,
            "predecessor": ({"stream_id": predecessor[0], "updated_at_ms": predecessor[1],
                             "state": predecessor[3]} if predecessor else None),
        },
        "findings": findings,
    }


async def _capture_sample(scope: Scope, start_ms: int, read_at_ms: int) -> dict[str, Any]:
    url = (os.getenv("PROBE_REDIS_URL") or "").strip()
    if not url:
        raise ValueError("missing_reader_url")
    store = RedisRuntimeStore(url, os.getenv("REDIS_KEY_PREFIX", "marketflow"), reader=True)
    ids = scope.to_state()
    quotes = store.key("micro.events", **ids)
    transition_key = store.key("micro.status.events", **ids)
    # Exclude the current Redis millisecond, avoiding a moving high-water at
    # the boundary. Stream IDs use the Redis clock, not exchange time.
    cutoff = f"({read_at_ms}-0"
    try:
        async with asyncio.timeout(READ_TIMEOUT_S):
            # No MULTI/EXEC requirement on the existing read-only ACL. These
            # point reads are not an atomic Redis snapshot.
            async with store.redis.pipeline(transaction=False) as pipe:
                pipe.get(store.key("micro.status", **ids))
                pipe.xrevrange(transition_key, max=cutoff, count=TRANSITION_LIMIT + 1)
                pipe.xrange(quotes, max=cutoff, count=1)
                pipe.xrevrange(quotes, max=cutoff, count=1)
                status, transitions, first, last = await pipe.execute()
    finally:
        await store.close()
    sample = _summarize_capture(scope, status, transitions, start_ms=start_ms, read_at_ms=read_at_ms)
    head = _quote_edge(first, scope, read_at_ms)
    tail = _quote_edge(last, scope, read_at_ms)
    sample["quote_edges"] = {"order": "redis_stream_id", "first": head, "last": tail}
    if head is None or tail is None:
        sample["findings"].append("redis_tape_empty")
    elif head.get("valid") is False or tail.get("valid") is False:
        sample["findings"].append("redis_tape_edge_invalid_or_after_cutoff")
    return sample


def _summarize_durable(rows: list, *, start_ms: int, read_at_ms: int) -> dict[str, Any]:
    sampled = rows[:DURABLE_SAMPLE_LIMIT]
    times = [row["exchange_ts_ms"] for row in sampled]
    capped = len(rows) > DURABLE_SAMPLE_LIMIT
    gaps = [a - b for a, b in zip(times, times[1:])]
    latencies = [row["received_ts_ms"] - row["exchange_ts_ms"] for row in sampled]
    degraded = sum(row["quality"] != "exact_feed" for row in sampled)
    holes = sum(gap >= MAX_EVENT_GAP_MS for gap in gaps)
    findings: list[str] = []
    if capped:
        findings.append("durable_sample_capped")
    if degraded:
        findings.append("durable_non_exact_or_unlabelled_events_observed")
    if holes:
        findings.append("durable_observation_holes")
    if latencies and min(latencies) < 0:
        findings.append("durable_exchange_ahead_of_receive_clock")
    return {
        "start_ms": start_ms, "end_ms_exclusive": read_at_ms, "sampled": len(sampled),
        "limit": DURABLE_SAMPLE_LIMIT, "capped": capped,
        "oldest_sampled_exchange_ms": times[-1] if times else None,
        "newest_sampled_exchange_ms": times[0] if times else None,
        "non_exact_or_unlabelled_events": degraded,
        "observation_holes": holes, "observation_hole_threshold_ms": MAX_EVENT_GAP_MS,
        "max_inter_observation_ms": max(gaps, default=None),
        "min_receive_minus_exchange_ms": min(latencies, default=None),
        "max_receive_minus_exchange_ms": max(latencies, default=None),
        "findings": findings,
    }


async def _durable_sample(scope: Scope, start_ms: int, read_at_ms: int) -> dict[str, Any]:
    url = (os.getenv("READER_DATABASE_URL") or "").strip()
    if not url:
        raise ValueError("missing_reader_url")
    async with asyncio.timeout(READ_TIMEOUT_S):
        conn = await asyncpg.connect(url, timeout=READ_TIMEOUT_S, command_timeout=READ_TIMEOUT_S)
        try:
            # Bind diagnostics to one read-only PG snapshot. This is not
            # atomic with the independently observed Redis stream cutoffs.
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                edge = await conn.fetchrow(_TAPE_EDGES, scope.symbol, scope.venue, read_at_ms)
                rows = await conn.fetch(_TAPE_SAMPLE, scope.symbol, scope.venue,
                                        read_at_ms, start_ms, DURABLE_SAMPLE_LIMIT + 1)
            return {**dict(edge), "window_sample": _summarize_durable(
                rows, start_ms=start_ms, read_at_ms=read_at_ms)}
        finally:
            await conn.close(timeout=READ_TIMEOUT_S)


async def _continuity_evidence(scope: Scope, start_ms: int, end_ms: int) -> dict[str, Any]:
    url = (os.getenv("READER_DATABASE_URL") or "").strip()
    if not url:
        raise ValueError("missing_reader_url")
    store = PostgresRuntimeStore(url)
    try:
        async with asyncio.timeout(READ_TIMEOUT_S):
            return await store.read_capture_continuity_evidence(
                scope, start_ms=start_ms, end_ms=end_ms,
                transition_limit=DEFAULT_POLICY.max_transition_history,
            )
    finally:
        await store.close()


async def inspect_coverage(
    scope: Scope, lookback_minutes: int, *, read_at_ms: int, interval_seconds: int = 10,
) -> dict[str, Any]:
    if not 1 <= lookback_minutes <= MAX_LOOKBACK_MINUTES or read_at_ms <= lookback_minutes * 60_000:
        raise ValueError("invalid coverage window")
    if interval_seconds not in (10, 15, 30):
        raise ValueError("interval_seconds must be 10, 15 or 30")
    start = read_at_ms - lookback_minutes * 60_000
    redis, postgres, continuity = await asyncio.gather(
        _capture_sample(scope, start, read_at_ms), _durable_sample(scope, start, read_at_ms),
        _continuity_evidence(scope, start, read_at_ms),
        return_exceptions=True,
    )
    findings: list[str] = []
    sources = {}
    error = False
    for name, result in (("redis", redis), ("postgres", postgres), ("continuity", continuity)):
        if isinstance(result, asyncio.CancelledError):
            raise result
        if isinstance(result, Exception):
            error = True
            findings.append(f"{name}_source_unavailable")
            # Do not print DSNs or connection error messages.
            sources[name] = {"error": type(result).__name__}
        else:
            sources[name] = result
    if isinstance(redis, dict):
        findings.extend(redis["findings"])
    if isinstance(postgres, dict):
        findings.extend(postgres["window_sample"]["findings"])
        oldest = postgres["oldest_exchange_ms"]
        newest = postgres["newest_exchange_ms"]
        if oldest is None:
            findings.append("durable_tape_empty")
        elif oldest > start:
            findings.append("durable_tape_starts_after_window")
        if newest is not None:
            postgres["latest_observation_age_ms"] = read_at_ms - newest
            if read_at_ms - newest >= MAX_EVENT_GAP_MS:
                findings.append("durable_observation_tail_before_window_end")
    if isinstance(continuity, dict):
        proof = verify_continuity(
            scope=scope, start_ms=start, end_ms=read_at_ms, read_at_ms=read_at_ms,
            interval_ms=interval_seconds * 1_000, evidence=continuity,
        )
    else:
        proof = {
            "policy_version": CONTINUITY_POLICY_VERSION, "status": "unknown",
            "live_eligible": False, "proven_continuous_from_ms": None,
            "proven_through_ms": None, "segment_id": None, "segment_seq": None,
            "watermark": None, "retention_floor_ms": None,
            "retention_required_ms": DEFAULT_POLICY.retention_ms,
            "eligible_closed_windows": None,
            "eligible_closed_buckets": {"10": None, "15": None, "30": None},
            "findings": ["continuity_source_unavailable"],
        }
    findings.extend(proof["findings"])
    status = "error" if error else proof["status"]
    return {
        "schema_version": 2, "policy": CONTINUITY_POLICY_VERSION,
        "policy_version": CONTINUITY_POLICY_VERSION,
        "policy_bounds": {
            "max_clock_skew_ms": DEFAULT_POLICY.max_clock_skew_ms,
            "max_observed_latency_ms": DEFAULT_POLICY.max_observed_latency_ms,
            "max_commit_lag_ms": DEFAULT_POLICY.max_commit_lag_ms,
            "retention_ms": DEFAULT_POLICY.retention_ms,
        },
        "scope": scope.to_state(),
        "window": {"start_ms": start, "end_ms": read_at_ms, "lookback_minutes": lookback_minutes},
        "interval_seconds": interval_seconds,
        "status": status,
        "live_eligible": bool(proof["live_eligible"] and status == "proven"),
        "proven_continuous_from_ms": proof["proven_continuous_from_ms"],
        "proven_through_ms": proof["proven_through_ms"],
        "segment_id": proof["segment_id"],
        "segment_seq": proof["segment_seq"],
        "watermark": proof["watermark"],
        "retention_floor_ms": proof["retention_floor_ms"],
        "eligible_closed_windows": proof["eligible_closed_windows"],
        "eligible_closed_buckets": proof["eligible_closed_buckets"],
        "findings": sorted(set(findings)),
        "sources": sources,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lookback-minutes", type=int, default=30, metavar="1..1440")
    parser.add_argument("--interval-seconds", type=int, default=10, choices=(10, 15, 30))
    parser.add_argument("--symbol", help="expected configured WebSocket symbol")
    parser.add_argument("--venue", help="expected configured WebSocket venue")
    args = parser.parse_args(argv)
    try:
        configured = configured_capture_scope(operator_env=True)
        scope = capture_scope(
            configured.symbol if args.symbol is None else args.symbol,
            configured.venue if args.venue is None else args.venue,
        )
        if scope != configured:
            print(json.dumps({"status": "refused", "reason": "scope_not_captured",
                              "scope": scope.to_state(), "capture_scope": configured.to_state(),
                              "live_eligible": False}))
            return 2
        result = asyncio.run(inspect_coverage(scope, args.lookback_minutes,
                                             read_at_ms=time.time_ns() // 1_000_000,
                                             interval_seconds=args.interval_seconds))
    except ValueError as exc:
        parser.error(str(exc))
    print(json.dumps(result, sort_keys=True))
    if result["status"] == "error":
        return 1
    return 0 if result["status"] == "proven" else 2


if __name__ == "__main__":
    raise SystemExit(main())
