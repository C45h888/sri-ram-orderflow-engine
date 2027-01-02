"""Standalone operator fit, evidence lookup, and Redis projection recovery.

Fit reads the bounded best-quote stream the old publisher used. These fits
are diagnostics, not proof of historical continuity or live admission.
PostgreSQL is the durable authority; Redis is only a latest projection.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from bisect import bisect_left, bisect_right
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from market_service.microstructure import (
    assemble_evidence,
    build_observations,
    input_hash,
    replay_events_from_payloads,
    replay_intervals,
    resolve_tick_size,
)
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.fitting_route_a import sensitivity_config
from market_service.runtime.capture_scope import capture_scope, configured_capture_scope
from market_service.runtime.scope import Scope


INTERVALS_S = (10, 15, 30)
WINDOWS_M = (15, 30, 60)
EVENT_LIMIT = 40_000
TRANSITION_LIMIT = 1_000
FIT_POLICY_VERSION = "operator-fit-v2"
# This bound only permits mapping a witnessed negative observer-time status
# inside an exchange-time bracket; it never grants a freshness/quality pass.
_MAX_BRACKET_SKEW_MS = 10_000
_ESTABLISHED_CAPTURE_STATES = ("running", "gap", "reconnecting", "connected")
_DEGRADED_CAPTURE_STATES = ("gap", "reconnecting", "connected", "starting", "stopped")


class _Finding(Exception):
    def __init__(self, status: str, reason: str, message: str, **details: Any):
        super().__init__(message)
        self.body = {"status": status, "reason": reason, "message": message, **details}


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise _Finding("invalid", "invalid_arguments", message)


def _scope(symbol: str, venue: str) -> Scope:
    try:
        return capture_scope(symbol, venue)
    except ValueError as exc:
        raise _Finding("invalid", "invalid_scope", str(exc)) from None


def _evidence_id(value: str) -> str:
    # PostgreSQL's legacy accessor treats falsey ids as requests for latest.
    # Reject blanks without trimming or otherwise changing an exact identity.
    if (not isinstance(value, str) or not value or value.strip() != value
            or len(value) > 128 or not value.isprintable()):
        raise _Finding("invalid", "invalid_evidence_id", "expected a nonblank exact evidence ID")
    return value


@dataclass(frozen=True)
class _FitRequest:
    interval_s: int
    window_m: int
    tick: Decimal

    @classmethod
    def from_args(cls, scope: Scope, args: argparse.Namespace) -> _FitRequest:
        try:
            capture = configured_capture_scope(operator_env=True)
        except ValueError as exc:
            raise _Finding("invalid", "invalid_capture_config", str(exc)) from None
        if scope != capture:
            raise _Finding(
                "invalid", "outside_capture_scope", "fit requires the configured WS capture scope",
                capture_scope=capture.to_state(),
            )
        try:
            frozen = resolve_tick_size(scope.symbol, scope.venue)
        except KeyError:
            raise _Finding("invalid", "unknown_tick", "no frozen tick for the capture scope") from None
        if args.tick_size is not None:
            try:
                tick = Decimal(args.tick_size)
            except InvalidOperation:
                raise _Finding("invalid", "invalid_tick", "tick size must be a positive decimal") from None
            if not tick.is_finite() or tick <= 0:
                raise _Finding("invalid", "invalid_tick", "tick size must be a positive decimal")
            if tick != frozen:
                raise _Finding(
                    "invalid", "tick_mismatch", "tick size does not match the frozen registry",
                    frozen_tick_size=str(frozen),
                )
        return cls(args.interval, args.fit_window, frozen)


def _in_scope(row: Any, scope: Scope) -> bool:
    return isinstance(row, dict) and (row.get("symbol"), row.get("venue")) == (
        scope.symbol, scope.venue,
    )


def _decode_events(
    latest_first: list[dict[str, Any]], scope: Scope,
) -> tuple[list[OrderBookEvent], int]:
    # The additive L2 ladder is unused by this fit; do not allocate/parse it
    # again. Stable exchange-time ordering preserves append order at ties.
    rows = [{k: v for k, v in row.items() if k != "l2"} for row in reversed(latest_first)]
    decoded, dropped = replay_events_from_payloads(rows)
    events = []
    for event in decoded:
        prev, curr = event.previous, event.current
        if any((q.symbol, q.venue) != (scope.symbol, scope.venue) for q in (prev, curr)):
            raise _Finding("error", "tape_scope_mismatch", "quote belongs to a different scope")
        try:
            prev.validate()
            curr.validate()
            if curr.exchange_ts_ms <= 0 or not event.contribution.is_finite() or any(
                not value.is_finite()
                for q in (prev, curr)
                for value in (q.bid_price, q.ask_price, q.bid_qty, q.ask_qty)
            ):
                raise ValueError("invalid quote")
        except (ArithmeticError, ValueError):
            dropped += 1
            continue
        events.append(event)
    events.sort(key=lambda event: event.current.exchange_ts_ms)
    return events, dropped


def _bbo(quote: BestQuoteState) -> tuple[Decimal, ...]:
    return quote.bid_price, quote.ask_price, quote.bid_qty, quote.ask_qty


def _observed_degradation(
    events: list[OrderBookEvent], transitions: list[dict[str, Any]], scope: Scope,
) -> tuple[list[dict[str, Any]], int, int]:
    spans = []
    previous = None
    for event in events:
        ts = event.current.exchange_ts_ms
        if event.previous.exchange_ts_ms > ts:
            spans.append({"quality": "reversed_transition", "start_ts_ms": ts, "end_ts_ms": ts + 1})
        if previous is not None and _bbo(previous) != _bbo(event.previous):
            # Update ids can legitimately skip; unequal quote fields cannot
            # be explained by omitted frames that left the BBO unchanged.
            spans.append({
                "quality": "missing_quote_transition",
                "start_ts_ms": min(previous.exchange_ts_ms + 1, ts), "end_ts_ms": ts + 1,
            })
        previous = event.current
    quote_breaks = len(spans)

    # The best-effort stream may miss recovery or outage rows: use observed
    # negative points only, never extrapolate or treat apparent running spans
    # as proof. Keep a conservative enclosing bracket on locally aligned tape.
    recv = [event.current.received_ts_ms for event in events]
    if any(a > b for a, b in zip(recv, recv[1:])):
        return spans, quote_breaks, 0
    points = {
        row["updated_at_ms"]
        for row in transitions
        if _in_scope(row, scope)
        and row.get("state") in _DEGRADED_CAPTURE_STATES
        and type(row.get("updated_at_ms")) is int
        and recv[0] <= row["updated_at_ms"] <= recv[-1]
    }
    mapped = 0
    for point in sorted(points):
        left = max(0, bisect_left(recv, point) - 1)
        right = min(len(events) - 1, bisect_right(recv, point))
        start, end = (events[index].current.exchange_ts_ms for index in (left, right))
        if all(recv[index] > 0 and abs(recv[index] - ts) <= _MAX_BRACKET_SKEW_MS
               for index, ts in ((left, start), (right, end))):
            spans.append({"quality": "capture_degraded", "start_ts_ms": start, "end_ts_ms": end + 1})
            mapped += 1
    return spans, quote_breaks, mapped


async def _build_fit(redis: Any, scope: Scope, request: _FitRequest) -> dict[str, Any]:
    ids = scope.to_state()
    try:
        status = await redis.read("micro.status", ids=ids)
    except Exception as exc:
        raise _Finding("error", "redis_status_read_failed", type(exc).__name__) from None
    if status is None:
        raise _Finding("insufficient", "missing_capture_status", "no status for the WS capture scope")
    if not _in_scope(status, scope):
        raise _Finding("error", "capture_status_scope_mismatch", "capture status belongs to another scope")
    if status.get("state") not in _ESTABLISHED_CAPTURE_STATES:
        raise _Finding("insufficient", "capture_not_established", "capture state is not established")

    try:
        rows = await redis.read("micro.events", ids=ids, count=EVENT_LIMIT + 1, newest_first=True) or []
    except Exception as exc:
        raise _Finding("error", "redis_tape_read_failed", type(exc).__name__) from None
    # The store filters malformed transport entries; a decoded sentinel
    # proves a cap hit, but its absence is not proof of exact coverage.
    limit_hit = len(rows) > EVENT_LIMIT
    events, dropped = _decode_events(rows[:EVENT_LIMIT], scope)
    del rows
    continuity = {
        "fit_policy_version": FIT_POLICY_VERSION,
        "tape_source": "redis_best_quote_stream",
        "continuity": "unproved",
        "continuity_reason": "capture_transition_history_is_best_effort",
        "route_b_eligible": False,
        "live_eligible": False,
        "event_row_limit": EVENT_LIMIT,
        "event_row_limit_hit": limit_hit,
        "events_total": len(events),
        "events_dropped_on_decode": dropped,
    }
    if not events:
        raise _Finding("insufficient", "empty_event_tape", "no usable best-quote events", coverage=continuity)

    end = events[-1].current.exchange_ts_ms
    start = end - request.window_m * 60_000
    oldest = events[0].current.exchange_ts_ms
    windowed = [e for e in events if e.current.exchange_ts_ms >= start]
    coverage = {
        **continuity,
        "requested_window_start_ms": start,
        "event_cutoff_ms": end,
        "oldest_event_ms": oldest,
        "requested_start_observed": oldest <= start,
        "events_in_window": len(windowed),
        "capture_state": status["state"],
        "capture_sequence_gaps": status.get("sequence_gaps"),
        "capture_reconnects": status.get("reconnects"),
    }
    if limit_hit and oldest >= start:
        raise _Finding("insufficient", "event_cap_in_window", "event cap may truncate the requested window",
                       coverage=coverage)
    if len(windowed) < 2:
        raise _Finding("insufficient", "thin_event_tape", "fewer than two events inside the requested window",
                       coverage=coverage)

    transitions: list[dict[str, Any]] = []
    try:
        transitions = await redis.read("micro.status.events", ids=ids, count=TRANSITION_LIMIT,
                                       newest_first=True) or []
        coverage["status_transitions_read"] = len(transitions)
    except Exception:
        # Without transitions continuity remains unknown; per-event negative
        # evidence is still used by replay. Do not equate failure with zero rows.
        coverage["status_transitions_read"] = None
    spans, quote_breaks, mapped = _observed_degradation(windowed, [*transitions, status], scope)
    intervals = [i for i in replay_intervals(windowed, interval_ms=request.interval_s * 1_000,
                                             degraded_spans=spans) if i.end_ts_ms <= end]
    coverage.update(
        quote_breaks=quote_breaks,
        mapped_degraded_status_points=mapped,
        intervals_closed=len(intervals),
        intervals_degraded=sum(i.quality == "sequence_gap" for i in intervals),
        intervals_used=sum(i.quality == "exact_feed" for i in intervals),
    )
    if not coverage["intervals_used"]:
        raise _Finding("insufficient", "no_usable_closed_intervals", "no usable closed fit intervals",
                       coverage=coverage)

    queue, _ = build_observations(intervals, tick_size=request.tick, sensitivity=True, events=windowed)
    fit_config = {
        **ids, "tick_size": str(request.tick), "interval_seconds": request.interval_s,
        "window_minutes": request.window_m, "fit_policy_version": FIT_POLICY_VERSION,
        **sensitivity_config(queue),
    }
    return assemble_evidence(
        intervals, **ids, tick_size=request.tick, interval_seconds=request.interval_s,
        evidence_id=f"ev-{input_hash(intervals, fit_config)[:16]}", generated_at_ms=end,
        events=windowed, coverage=coverage,
    ).to_dict()


# Compare and SET inside one Redis operation. A retry for the same id repairs
# an unsynchronised projection from the authoritative durable row. For other
# ids order by completed window, then event anchor, then a stable id tie-break.
# Unknown/corrupt current state is not an invitation to overwrite it.
_COMPARE_AND_PROJECT = """
local function exact_ms(value)
    return type(value) == 'number' and value > 0 and value < 9007199254740992
           and math.floor(value) == value
end
local current = redis.call('GET', KEYS[1])
if current then
    local ok, doc = pcall(cjson.decode, current)
    if not ok or type(doc) ~= 'table' or doc.symbol ~= ARGV[5]
       or doc.venue ~= ARGV[6] or type(doc.evidence_id) ~= 'string'
       or doc.evidence_id == '' or not exact_ms(doc.window_end_ms)
       or not exact_ms(doc.generated_at_ms) then
        return -1
    end
    if current == ARGV[1] then return 2 end
    local finish, anchor = tonumber(ARGV[2]), tonumber(ARGV[3])
    if doc.evidence_id ~= ARGV[4] and (doc.window_end_ms > finish
       or (doc.window_end_ms == finish and (doc.generated_at_ms > anchor
       or (doc.generated_at_ms == anchor and doc.evidence_id > ARGV[4])))) then
        return 0
    end
end
redis.call('SET', KEYS[1], ARGV[1])
return 1
"""


def _validate_evidence(row: Any, scope: Scope, evidence_id: str | None, *, source: str) -> None:
    if not _in_scope(row, scope) or not isinstance(row.get("evidence_id"), str) or (
        not row["evidence_id"].strip() or (evidence_id is not None and row["evidence_id"] != evidence_id)
    ):
        raise _Finding("error", "evidence_identity_mismatch", f"unexpected evidence returned by {source}")


async def _read_durable(postgres: Any, scope: Scope, evidence_id: str | None) -> dict[str, Any] | None:
    if evidence_id is not None:
        _evidence_id(evidence_id)
    try:
        row = await postgres.read_microstructure_evidence(scope.symbol, scope.venue, evidence_id)
    except Exception as exc:
        raise _Finding("error", "postgres_read_failed", type(exc).__name__) from None
    if row is not None:
        _validate_evidence(row, scope, evidence_id, source="postgres")
    return row


async def _project(redis: Any, scope: Scope, evidence: dict[str, Any]) -> str:
    evidence_id = evidence["evidence_id"]
    # Keep namespace/schema validation but do not transform an immutable row.
    if redis._contract("micro.evidence", evidence) != evidence:
        raise ValueError("projection would change the durable evidence")
    finish, anchor = evidence["window_end_ms"], evidence["generated_at_ms"]
    if any(type(ts) is not int or not 0 < ts < 2**53 for ts in (finish, anchor)):
        raise ValueError("invalid projection ordering timestamp")
    result = await redis.redis.eval(
        _COMPARE_AND_PROJECT, 1, redis.key("micro.evidence", **scope.to_state()),
        json.dumps(evidence, sort_keys=True, separators=(",", ":"), allow_nan=False),
        finish, anchor, evidence_id, scope.symbol, scope.venue,
    )
    if result not in (0, 1, 2):
        raise ValueError("invalid current Redis projection")
    return {0: "kept_newer", 1: "updated", 2: "unchanged"}[result]


async def _publication_result(
    redis: Any, scope: Scope, evidence: dict[str, Any], pg_status: str,
) -> dict[str, Any]:
    result = {"postgres_status": pg_status, "evidence_id": evidence["evidence_id"], "evidence": evidence}
    try:
        redis_status = await _project(redis, scope, evidence)
    except Exception as exc:
        # A timed-out SET may have committed. Exact-id recovery is safe even
        # then and does not need the capture tape to still exist.
        return {
            **result, "status": "error", "reason": "redis_projection_failed",
            "message": type(exc).__name__, "redis_status": "unconfirmed",
            "persisted": {"postgres": True, "redis": None},
            "recoverable": True,
        }
    return {
        **result, "status": "ok", "redis_status": redis_status,
        "persisted": {"postgres": True, "redis": redis_status != "kept_newer"},
    }


async def _publish_fit(redis: Any, postgres: Any, scope: Scope, request: _FitRequest) -> dict[str, Any]:
    candidate = await _build_fit(redis, scope, request)
    evidence_id = candidate["evidence_id"]
    try:
        inserted = await postgres.insert_microstructure_evidence(candidate)
    except Exception as exc:
        raise _Finding(
            "error", "postgres_insert_failed", type(exc).__name__, evidence_id=evidence_id,
            persisted={"postgres": None, "redis": False},
        ) from None
    if inserted:
        return await _publication_result(redis, scope, candidate, "inserted")
    # Only the exact immutable winner may be projected. The new candidate can
    # have the same statistical identity and different coverage metadata.
    durable = await _read_durable(postgres, scope, evidence_id)
    if durable is None:
        raise _Finding("error", "missing_conflict_row", "conflict has no matching durable row",
                       evidence_id=evidence_id, persisted={"postgres": None, "redis": False})
    return await _publication_result(redis, scope, durable, "already_present")


@asynccontextmanager
async def _open_postgres():
    database_url = (os.getenv("DATABASE_URL") or "").strip()
    if not database_url:
        raise _Finding("error", "postgres_not_configured", "DATABASE_URL is required")
    from market_service.runtime.postgres_store import PostgresRuntimeStore

    store = PostgresRuntimeStore(database_url)
    try:
        yield store
    finally:
        with suppress(Exception):
            await store.close()


@asynccontextmanager
async def _open_redis():
    from market_service.runtime.redis_store import RedisRuntimeStore

    store = RedisRuntimeStore(os.getenv("REDIS_URL", "redis://market_writer@redis:6379/0"),
                              os.getenv("REDIS_KEY_PREFIX", "marketflow"))
    try:
        yield store
    finally:
        with suppress(Exception):
            await store.close()


async def _run(args: argparse.Namespace, scope: Scope, request: _FitRequest | None,
               evidence_id: str | None) -> dict[str, Any]:
    async with AsyncExitStack() as stack:
        postgres = await stack.enter_async_context(_open_postgres())
        if request is not None:
            redis = await stack.enter_async_context(_open_redis())
            return await _publish_fit(redis, postgres, scope, request)

        evidence = await _read_durable(postgres, scope, evidence_id)
        if args.command == "recover" and evidence is not None:
            try:
                redis = await stack.enter_async_context(_open_redis())
            except Exception as exc:
                raise _Finding(
                    "error", "redis_projection_failed", type(exc).__name__, evidence_id=evidence_id,
                    evidence=evidence, postgres_status="already_present", redis_status="not_attempted",
                    persisted={"postgres": True, "redis": False}, recoverable=True,
                ) from None
            return await _publication_result(redis, scope, evidence, "already_present")

        mode = "exact" if evidence_id is not None else "latest"
        source = "postgres" if evidence is not None else None
        fallback_checked = evidence is None and mode == "latest" and args.redis_fallback
        if fallback_checked:
            try:
                redis = await stack.enter_async_context(_open_redis())
                evidence = await redis.read("micro.evidence", ids=scope.to_state())
            except Exception as exc:
                raise _Finding("error", "redis_fallback_read_failed", type(exc).__name__,
                               mode=mode, postgres_found=False) from None
            if evidence is not None:
                _validate_evidence(evidence, scope, None, source="redis_projection")
                source = "redis_projection"

        return {
            "status": "ok" if evidence is not None else "not_found",
            "mode": mode, "source": source, "postgres_found": source == "postgres",
            "redis_fallback_checked": fallback_checked,
            "evidence": evidence,
            "evidence_id": evidence["evidence_id"] if evidence is not None else evidence_id,
        }


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    fit = commands.add_parser("fit", help="publish a diagnostic fit for the configured WS capture")
    read = commands.add_parser("evidence", help="read evidence from the durable ledger")
    recover = commands.add_parser("recover", help="project one exact durable ID without running a fit")
    for command in (fit, read, recover):
        command.add_argument("symbol", help="explicit market symbol")
        command.add_argument("--venue", required=True, help="spot or futures (aliases accepted)")
    fit.add_argument("--interval", type=int, choices=INTERVALS_S, default=10, help="interval seconds")
    fit.add_argument("--fit-window", type=int, choices=WINDOWS_M, default=30, help="fit window minutes")
    fit.add_argument("--tick-size", help="assert the frozen instrument tick; never override it")
    read_mode = read.add_mutually_exclusive_group(required=True)
    read_mode.add_argument("--evidence-id", help="exact evidence ID, no fallback")
    read_mode.add_argument("--latest", action="store_true", help="read the newest durable window")
    read.add_argument("--redis-fallback", action="store_true", help="with --latest, use Redis on a PG miss")
    recover.add_argument("--evidence-id", required=True, help="exact durable evidence ID to recover")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Emit one JSON payload; exit 0 success, 1 error, 2 invalid, 3 absent/insufficient."""
    args = None
    scope = None
    try:
        args = _parser().parse_args(argv)
        scope = _scope(args.symbol, args.venue)
        request = _FitRequest.from_args(scope, args) if args.command == "fit" else None
        evidence_id = getattr(args, "evidence_id", None)
        if evidence_id is not None:
            _evidence_id(evidence_id)
        if getattr(args, "redis_fallback", False) and evidence_id is not None:
            raise _Finding("invalid", "exact_fallback_disallowed", "--redis-fallback requires --latest")
        body = asyncio.run(_run(args, scope, request, evidence_id))
    except _Finding as exc:
        body = exc.body
    except Exception as exc:
        body = {"status": "error", "reason": "operator_command_failed", "message": type(exc).__name__}
    if args is not None:
        body = {"command": args.command, **body}
    if scope is not None:
        body = {"scope": scope.to_state(), **body}
    try:
        encoded = json.dumps(body, sort_keys=True, allow_nan=False)
    except (TypeError, ValueError):
        print('{"status":"error","reason":"invalid_result_json"}')
        return 1
    print(encoded)
    return {"ok": 0, "error": 1, "invalid": 2, "insufficient": 3, "not_found": 3}[body["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
