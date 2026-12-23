"""Read-only, fail-closed live acquisition for the approved OFI pilot.

This module is the trusted input adapter for stage 3-2. It uses only the
reader roles and named queries created by stage 3-1: the scenario Redis
reader for capture status/events and the scenario Postgres role for the
four scoped continuity/tape views. It never falls back to writer URLs,
never treats an unavailable source as usable coverage, and refuses rather
than lowering a continuity or scope gate.

The adapter is deliberately separate from the Hermes read tool. Both share
the same store declarations and reader-role discipline, but acquisition here
needs raw bounded rows rather than the model-facing view projection.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import replace
from typing import Any
from urllib.parse import parse_qsl, unquote, urlsplit

import asyncpg
from redis.asyncio import Redis

from market_service.microstructure.continuity import (
    CONTINUITY_POLICY_VERSION, DEFAULT_POLICY, verify_continuity,
)
from market_service.microstructure.contracts import OrderBookEvent
from market_service.market_calculation.contracts import (
    CalculationEnvelope, OFIRequest, Reason,
)
from market_service.market_calculation.frame import (
    MAX_ROWS, FrameError, TapeRow, TapeSlice, freeze_frame,
    registered_tick_evidence,
)
from market_service.market_calculation.inputs import FrozenInputs
from market_service.market_calculation.operation import LiveAttestation
from market_service.runtime.capture_scope import capture_scope
from market_service.runtime.redis_credentials import redis_password_options
from market_service.runtime.redis_store import NAMESPACES
from market_service.runtime.scope import Scope

log = logging.getLogger("market_scenario_inputs")

PILOT_SCOPE = Scope("SOLUSDT", "futures")
PILOT_OPERATION = "ofi_exceedance"
PILOT_HORIZON = "15m"
PILOT_INTERVAL_SECONDS = 10
PILOT_WINDOW_MINUTES = 20
PILOT_LOOKBACK_MS = PILOT_WINDOW_MINUTES * 60_000
FRAME_CONTEXT_MS = 60_000
STATUS_STALE_MS = 12_000
CONTINUITY_TRANSITION_LIMIT = 512
CONTINUITY_SEGMENT_LIMIT = 32
READ_TIMEOUT_S = 5.0


class ScenarioInputError(Exception):
    """A source problem safe to expose as a typed reason code."""

    def __init__(self, code: str, *, source: str | None = None, detail: str | None = None):
        super().__init__(code)
        self.code = code
        self.source = source
        self.detail = detail


def _refusal_envelope(
    request: OFIRequest, status: str, code: str, **details: Any,
) -> CalculationEnvelope:
    from market_service.market_calculation.registry import OPERATIONS

    spec = OPERATIONS[request.operation]
    return CalculationEnvelope(
        operation=spec.name,
        method_version=spec.method_version,
        policy_version=spec.policy_version,
        request=request.to_dict(),
        status=status,  # type: ignore[arg-type]
        reason=Reason(code, details),
        snapshot={"id": None, "as_of_ms": None, "anchor_update_id": None, "read_at_ms": None},
        coverage={"live_eligible": False, "continuity": "not_attested"},
        sources=[], result=None,
    )


def pilot_request_problem(request: OFIRequest) -> tuple[str, str, dict[str, Any]] | None:
    """Return the stable refusal for a valid request outside the approved pilot."""
    if request.scope != PILOT_SCOPE:
        return "refused", "symbol_not_captured", {
            "requested_scope": request.scope.to_state(),
            "configured_scope": PILOT_SCOPE.to_state(),
        }
    if request.horizon != PILOT_HORIZON:
        return "refused", "unsupported_horizon", {
            "requested_horizon": request.horizon,
            "supported_horizons": [PILOT_HORIZON],
        }
    if request.interval_seconds != PILOT_INTERVAL_SECONDS:
        return "refused", "unsupported_interval", {
            "requested_interval_seconds": request.interval_seconds,
            "supported_interval_seconds": [PILOT_INTERVAL_SECONDS],
        }
    if (request.fit_window_minutes != PILOT_WINDOW_MINUTES
            or request.distribution_lookback_minutes != PILOT_WINDOW_MINUTES):
        return "refused", "unsupported_window", {
            "supported_fit_window_minutes": PILOT_WINDOW_MINUTES,
            "supported_distribution_lookback_minutes": PILOT_WINDOW_MINUTES,
        }
    return None


def _json_object(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="strict")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, RecursionError):
            return None
    return raw if isinstance(raw, dict) else None


def _ms_from_stream_id(entry_id: str) -> int:
    return int(entry_id.split("-", 1)[0])


def _status_matches(row: dict[str, Any], scope: Scope) -> bool:
    return row.get("symbol") == scope.symbol and row.get("venue") == scope.venue


def _checked_event(
    payload: Any, scope: Scope, *, row_update_id: int | None = None,
    row_exchange_ms: int | None = None, row_received_ms: int | None = None,
    row_quality: str | None = None, available_at_ms: int,
) -> OrderBookEvent:
    doc = _json_object(payload)
    if doc is None:
        raise ScenarioInputError("tape_payload_invalid")
    try:
        event = OrderBookEvent.from_dict(doc)
    except (KeyError, TypeError, ValueError, ArithmeticError):
        raise ScenarioInputError("tape_payload_invalid") from None
    current = event.current
    if (current.symbol != scope.symbol or current.venue != scope.venue
            or event.previous.symbol != scope.symbol or event.previous.venue != scope.venue):
        raise ScenarioInputError("tape_scope_mismatch")
    if row_update_id is not None and current.update_id != row_update_id:
        raise ScenarioInputError("tape_metadata_mismatch")
    if row_exchange_ms is not None and current.exchange_ts_ms != row_exchange_ms:
        raise ScenarioInputError("tape_metadata_mismatch")
    if row_received_ms is not None and current.received_ts_ms != row_received_ms:
        raise ScenarioInputError("tape_metadata_mismatch")
    if row_quality is not None and row_quality != event.source_quality:
        raise ScenarioInputError("tape_quality_mismatch")
    if available_at_ms < current.received_ts_ms:
        raise ScenarioInputError("incompatible_source_clocks")
    return event


async def _read_continuity_evidence_views(
    conn: asyncpg.Connection, scope: Scope, *, start_ms: int, end_ms: int,
    transition_limit: int = CONTINUITY_TRANSITION_LIMIT,
    segment_limit: int = CONTINUITY_SEGMENT_LIMIT,
) -> dict[str, Any]:
    """Read the same bounded v2 proof bundle through scenario_ro's views.

    The view definitions filter the configured pair; predicates are repeated
    so the query remains scoped if a view definition is reviewed/changed.
    """
    db_now_ms = await conn.fetchval(
        "SELECT CEIL(EXTRACT(EPOCH FROM now()) * 1000)::bigint"
    )
    segments = await conn.fetch(
        """SELECT symbol, venue, segment_id, writer_session_id,
                  segment_seq, open_reason, close_reason, state,
                  opened_observer_ms,
                  CEIL(EXTRACT(EPOCH FROM opened_at)*1000)::bigint AS opened_at_ms,
                  closed_observer_ms,
                  CEIL(EXTRACT(EPOCH FROM closed_at)*1000)::bigint AS closed_at_ms,
                  start_update_id, start_exchange_ts_ms, start_received_ts_ms,
                  last_raw_seq, last_quote_seq, committed_update_id,
                  committed_exchange_ts_ms, committed_received_ts_ms,
                  committed_observer_ms,
                  CEIL(EXTRACT(EPOCH FROM committed_at)*1000)::bigint AS committed_at_ms,
                  config
           FROM scenario_read.microstructure_capture_segment
           WHERE symbol=$1 AND venue=$2
           ORDER BY segment_seq DESC LIMIT $3""",
        scope.symbol, scope.venue, segment_limit,
    )
    segment_rows = [dict(row) for row in segments]
    evidence: dict[str, Any] = {
        "evidence_version": "capture-continuity-evidence-v2",
        "db_now_ms": int(db_now_ms),
        "segments": segment_rows,
        "transitions": [],
        "transitions_capped": False,
    }
    if not segment_rows:
        return evidence
    latest = segment_rows[0]
    segment_id = latest["segment_id"]
    last_raw = int(latest["last_raw_seq"] or 0)
    last_quote = int(latest["last_quote_seq"] or 0)
    committed_exchange = latest["committed_exchange_ts_ms"]
    proof_end = (
        min(end_ms, int(committed_exchange))
        if isinstance(committed_exchange, int) else end_ms
    )
    evidence["window"] = {
        "start_ms": start_ms, "end_ms": end_ms, "proof_end_ms": proof_end,
    }
    transition_rows = await conn.fetch(
        """SELECT transition_seq, segment_id, writer_session_id,
                  observer_at_ms,
                  CEIL(EXTRACT(EPOCH FROM recorded_at)*1000)::bigint AS recorded_at_ms,
                  from_state, to_state, error_code
           FROM scenario_read.microstructure_capture_transition
           WHERE symbol=$1 AND venue=$2 AND segment_id=$3
           ORDER BY transition_seq DESC LIMIT $4""",
        scope.symbol, scope.venue, segment_id, transition_limit + 1,
    )
    evidence["transitions_capped"] = len(transition_rows) > transition_limit
    evidence["transitions"] = [dict(row) for row in transition_rows[:transition_limit]]
    predecessor = await conn.fetchrow(
        """SELECT quote_seq, frame_seq, update_id, exchange_ts_ms,
                  received_ts_ms, source_quality
           FROM scenario_read.microstructure_event_tape
           WHERE symbol=$1 AND venue=$2 AND segment_id=$3
             AND quote_seq <= $4 AND exchange_ts_ms <= $5
           ORDER BY exchange_ts_ms DESC, update_id DESC, quote_seq DESC
           LIMIT 1""",
        scope.symbol, scope.venue, segment_id, last_quote, start_ms,
    )
    pred_seq = int(predecessor["quote_seq"]) if (
        predecessor is not None and isinstance(predecessor["quote_seq"], int)
        and predecessor["quote_seq"] >= 1
    ) else 0
    pred_frame = int(predecessor["frame_seq"]) if (
        predecessor is not None and isinstance(predecessor["frame_seq"], int)
        and predecessor["frame_seq"] >= 1
    ) else 0
    quote_stats = await conn.fetchrow(
        """WITH q AS (
               SELECT quote_seq, update_id, exchange_ts_ms, received_ts_ms,
                      source_quality, quote_seq > $4 AS in_window,
                      LAG(update_id) OVER (ORDER BY quote_seq) AS prev_uid,
                      LAG(exchange_ts_ms) OVER (ORDER BY quote_seq) AS prev_ex,
                      LAG(received_ts_ms) OVER (ORDER BY quote_seq) AS prev_rcv
               FROM scenario_read.microstructure_event_tape
               WHERE symbol=$1 AND venue=$2 AND segment_id=$3
                 AND quote_seq >= $4 AND quote_seq <= $5
                 AND exchange_ts_ms <= $6
           )
           SELECT COALESCE(COUNT(*) FILTER (WHERE in_window), 0)::bigint AS count,
                  COALESCE(MIN(quote_seq) FILTER (WHERE in_window), 0)::bigint AS min_seq,
                  COALESCE(MAX(quote_seq) FILTER (WHERE in_window), 0)::bigint AS max_seq,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window
                        AND source_quality IS DISTINCT FROM 'exact_feed'
                  ), 0)::bigint AS bad_window_quality,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window AND (
                          update_id <= prev_uid OR exchange_ts_ms < prev_ex
                          OR received_ts_ms < prev_rcv)), 0)::bigint AS order_break
           FROM q""",
        scope.symbol, scope.venue, segment_id, pred_seq, last_quote, end_ms,
    )
    stats = dict(quote_stats)
    frames = await conn.fetchrow(
        """WITH ordered AS (
               SELECT frame_seq, first_update_id, final_update_id,
                      previous_update_id, book_update_id_before,
                      book_update_id_after, exchange_ts_ms, received_ts_ms,
                      frame_seq > $4 AS in_window,
                      LAG(frame_seq) OVER (ORDER BY frame_seq) AS prev_seq,
                      LAG(book_update_id_after) OVER (ORDER BY frame_seq) AS prev_after
               FROM scenario_read.microstructure_capture_frame
               WHERE symbol=$1 AND venue=$2 AND segment_id=$3
                 AND frame_seq >= $4 AND frame_seq <= $5
                 AND exchange_ts_ms <= $6
           )
           SELECT COALESCE(COUNT(*) FILTER (WHERE in_window), 0)::bigint AS count,
                  COALESCE(MIN(frame_seq) FILTER (WHERE in_window), 0)::bigint AS min_seq,
                  COALESCE(MAX(frame_seq) FILTER (WHERE in_window), 0)::bigint AS max_seq,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window AND prev_seq IS NOT NULL
                        AND frame_seq <> prev_seq + 1
                  ), 0)::bigint AS seq_break,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window AND prev_after IS NOT NULL
                        AND book_update_id_before <> prev_after
                  ), 0)::bigint AS book_chain_break,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window AND frame_seq > 1 AND $7 = 'futures'
                        AND book_update_id_after > book_update_id_before
                        AND previous_update_id IS DISTINCT FROM book_update_id_before
                  ), 0)::bigint AS pu_mismatch,
                  COALESCE(COUNT(*) FILTER (
                      WHERE (in_window AND frame_seq = 1
                             AND book_update_id_before <> $8)
                         OR (in_window AND frame_seq = 1 AND $7 = 'futures'
                             AND (previous_update_id IS NULL
                                  OR previous_update_id > $8
                                  OR final_update_id <= $8))
                         OR (in_window AND frame_seq = 1 AND $7 = 'spot'
                             AND (first_update_id > $8 + 1
                                  OR final_update_id <= $8))
                  ), 0)::bigint AS bridge_boundary_bad,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window AND frame_seq > 1 AND $7 = 'spot'
                        AND book_update_id_after > book_update_id_before
                        AND (first_update_id > book_update_id_before + 1
                             OR final_update_id <= book_update_id_before)
                  ), 0)::bigint AS spot_missed,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window AND (
                          final_update_id < first_update_id
                          OR book_update_id_after < book_update_id_before
                          OR (book_update_id_after = book_update_id_before
                              AND final_update_id > book_update_id_before))
                  ), 0)::bigint AS invalid_range,
                  COALESCE(COUNT(*) FILTER (
                      WHERE in_window
                        AND book_update_id_after > book_update_id_before
                        AND final_update_id <> book_update_id_after
                  ), 0)::bigint AS advanced_after_mismatch,
                  COALESCE(MAX(received_ts_ms - exchange_ts_ms) FILTER (WHERE in_window), 0)::bigint
                      AS max_receive_lag_ms,
                  COALESCE(MIN(received_ts_ms - exchange_ts_ms) FILTER (WHERE in_window), 0)::bigint
                      AS min_receive_lag_ms
           FROM ordered""",
        scope.symbol, scope.venue, segment_id, pred_frame, last_raw,
        end_ms, scope.venue, latest["start_update_id"],
    )
    missing_quote = await conn.fetchval(
        """SELECT COUNT(*)::bigint
           FROM scenario_read.microstructure_capture_frame f
           WHERE f.symbol=$1 AND f.venue=$2 AND f.segment_id=$3
             AND f.frame_seq > $4 AND f.frame_seq <= $5
             AND f.exchange_ts_ms <= $6
             AND f.produced_quote_seq IS NOT NULL
             AND NOT EXISTS (
                 SELECT 1 FROM scenario_read.microstructure_event_tape q
                 WHERE q.symbol=f.symbol AND q.venue=f.venue
                   AND q.segment_id=f.segment_id
                   AND q.frame_seq=f.frame_seq
                   AND q.quote_seq=f.produced_quote_seq
             )""",
        scope.symbol, scope.venue, segment_id, pred_frame, last_raw, end_ms,
    )
    orphan_quote = await conn.fetchval(
        """SELECT COUNT(*)::bigint
           FROM scenario_read.microstructure_event_tape q
           WHERE q.symbol=$1 AND q.venue=$2 AND q.segment_id=$3
             AND q.quote_seq > $4 AND q.quote_seq <= $5
             AND q.exchange_ts_ms <= $6
             AND NOT EXISTS (
                 SELECT 1 FROM scenario_read.microstructure_capture_frame f
                 WHERE f.symbol=q.symbol AND f.venue=q.venue
                   AND f.segment_id=q.segment_id
                   AND f.frame_seq=q.frame_seq
                   AND f.produced_quote_seq=q.quote_seq
             )""",
        scope.symbol, scope.venue, segment_id, pred_seq, last_quote, end_ms,
    )
    evidence.update({
        "segment_quote": {
            "stats": stats,
            "predecessor": dict(predecessor) if predecessor else None,
        },
        "segment_frames": dict(frames),
        "link": {
            "missing_quote": int(missing_quote or 0),
            "orphan_quote": int(orphan_quote or 0),
        },
    })
    return evidence


class LiveScenarioEvaluator:
    """Evaluator over the existing registry using a scoped live snapshot."""

    def __init__(
        self, *, redis: Redis, postgres: asyncpg.Pool, scope: Scope,
        redis_prefix: str = "marketflow",
    ) -> None:
        if scope != PILOT_SCOPE:
            raise ValueError("live scenario evaluator only supports SOLUSDT/futures")
        self.redis = redis
        self.postgres = postgres
        self.scope = scope
        self.redis_prefix = redis_prefix.strip(":")
        # Resolve keys from the same namespace declaration used by the current
        # probe/market_read surface, so reader and writer naming cannot drift.
        self._status_key = self._declared_key("micro.status", scope)
        self._events_key = self._declared_key("micro.events", scope)
        self._status_events_key = self._declared_key("micro.status.events", scope)

    def _declared_key(self, namespace: str, scope: Scope) -> str:
        template = NAMESPACES[namespace].template
        return f"{self.redis_prefix}:{template.format(symbol=scope.symbol, venue=scope.venue)}"

    async def verify_startup(self) -> None:
        """Fail before serving when either reader identity is unusable."""
        try:
            await self.redis.get(self._status_key)
        except Exception as exc:  # noqa: BLE001 — sanitized startup failure
            raise RuntimeError("scenario Redis reader is unavailable or unauthorized") from exc
        try:
            from market_service.commands.scenario_reader_role import verify_reader_connection

            async with self.postgres.acquire() as conn:
                await verify_reader_connection(conn, self.scope)
        except Exception as exc:  # noqa: BLE001 — sanitized startup failure
            raise RuntimeError("scenario Postgres reader is unavailable or unauthorized") from exc

    async def _read_postgres(
        self, start_ms: int, end_ms: int,
    ) -> tuple[int, dict[str, Any], list[asyncpg.Record], bool]:
        from market_service.commands.scenario_reader_role import verify_reader_connection

        async with self.postgres.acquire() as conn:
            await verify_reader_connection(conn, self.scope)
            async with conn.transaction(isolation="repeatable_read", readonly=True):
                db_now_ms = int(await conn.fetchval(
                    "SELECT CEIL(EXTRACT(EPOCH FROM now()) * 1000)::bigint"
                ))
                # Re-anchor the proof window to the database clock observed by
                # this exact snapshot; the caller's requested duration is kept.
                start_ms = db_now_ms - (end_ms - start_ms)
                end_ms = db_now_ms
                evidence = await _read_continuity_evidence_views(
                    conn, self.scope, start_ms=start_ms, end_ms=end_ms,
                )
                rows = await conn.fetch(
                    """SELECT payload, update_id, exchange_ts_ms, received_ts_ms,
                              CEIL(EXTRACT(EPOCH FROM captured_at)*1000)::bigint
                                  AS captured_at_ms,
                              source_quality
                       FROM scenario_read.microstructure_event_tape
                       WHERE symbol=$1 AND venue=$2
                         AND exchange_ts_ms >= $3 AND exchange_ts_ms <= $4
                         AND received_ts_ms <= $4
                         AND captured_at <= to_timestamp($4 / 1000.0)
                       ORDER BY exchange_ts_ms ASC, update_id ASC
                       LIMIT $5""",
                    self.scope.symbol, self.scope.venue, start_ms - FRAME_CONTEXT_MS,
                    end_ms, MAX_ROWS + 1,
                )
                capped = len(rows) > MAX_ROWS
                return end_ms, evidence, list(rows[:MAX_ROWS]), capped

    async def _read_redis(
        self, *, start_ms: int, end_ms: int,
    ) -> tuple[list[TapeRow], bool, dict[str, Any]]:
        raw_status = await self.redis.get(self._status_key)
        status = _json_object(raw_status)
        if status is None:
            raise ScenarioInputError("capture_status_missing", source="redis")
        if not _status_matches(status, self.scope):
            raise ScenarioInputError("capture_status_scope_mismatch", source="redis")
        updated = status.get("updated_at_ms")
        if (type(updated) is not int or updated <= 0 or updated > end_ms):
            raise ScenarioInputError("capture_status_invalid", source="redis")
        if status.get("state") != "running":
            raise ScenarioInputError("capture_not_running", source="redis")
        if end_ms - updated > STATUS_STALE_MS:
            raise ScenarioInputError("capture_status_stale", source="redis")

        transition_entries = await self.redis.xrevrange(
            self._status_events_key, max=f"({end_ms}-0",
            count=CONTINUITY_TRANSITION_LIMIT + 1,
        )
        transition_summary: dict[str, Any] = {
            "sampled": len(transition_entries or []),
            "capped": len(transition_entries or []) > CONTINUITY_TRANSITION_LIMIT,
        }
        if transition_entries:
            _tid, fields = transition_entries[0]
            transition = _json_object((fields or {}).get("payload"))
            if transition is None or not _status_matches(transition, self.scope):
                raise ScenarioInputError("capture_transition_invalid", source="redis")
            stamp = transition.get("updated_at_ms")
            if type(stamp) is not int or stamp <= 0 or stamp > end_ms:
                raise ScenarioInputError("capture_transition_invalid", source="redis")
            if stamp > updated and transition.get("to_state") != status.get("state"):
                raise ScenarioInputError("capture_transition_inconsistent", source="redis")
            if transition.get("to_state") != "running":
                raise ScenarioInputError("capture_not_running", source="redis")
            transition_summary.update({
                "latest_state": transition.get("to_state"),
                "latest_updated_at_ms": stamp,
            })
        else:
            transition_summary["latest_state"] = None

        entries = await self.redis.xrange(
            self._events_key, min=f"{start_ms - FRAME_CONTEXT_MS}-0",
            max=f"({end_ms}-0", count=MAX_ROWS + 1,
        )
        capped = len(entries or []) > MAX_ROWS
        rows: list[TapeRow] = []
        for entry_id, fields in list(entries or [])[:MAX_ROWS]:
            available = _ms_from_stream_id(str(entry_id))
            payload = (fields or {}).get("payload")
            try:
                event = _checked_event(payload, self.scope, available_at_ms=available)
            except ScenarioInputError:
                raise
            rows.append(TapeRow(event, available))
        summary = {
            "capture_status_age_ms": end_ms - updated,
            "capture_transitions": transition_summary,
            "events_key": self._events_key,
        }
        return rows, capped, summary

    async def evaluate_live(self, request: OFIRequest) -> CalculationEnvelope:
        if not isinstance(request, OFIRequest):
            raise TypeError("live scenario evaluator requires an OFIRequest")
        problem = pilot_request_problem(request)
        if problem is not None:
            status, code, details = problem
            return _refusal_envelope(request, status, code, **details)
        try:
            read_at_ms, evidence, pg_rows, pg_capped = await self._read_postgres(
                start_ms=0, end_ms=PILOT_LOOKBACK_MS,
            )
        except Exception as exc:  # noqa: BLE001 — sanitized source error
            log.warning("scenario postgres source unavailable: %s", type(exc).__name__)
            return _refusal_envelope(request, "error", "source_unavailable", source="postgres")
        start_ms = read_at_ms - PILOT_LOOKBACK_MS
        proof = verify_continuity(
            scope=self.scope, start_ms=start_ms, end_ms=read_at_ms,
            read_at_ms=read_at_ms, interval_ms=PILOT_INTERVAL_SECONDS * 1_000,
            evidence=evidence, policy=DEFAULT_POLICY,
        )
        if proof.get("status") != "proven" or not proof.get("live_eligible"):
            return _refusal_envelope(
                request, "refused", "live_continuity_unproved",
                continuity_status=proof.get("status"),
                findings=list(proof.get("findings") or [])[:32],
            )
        if pg_capped:
            return _refusal_envelope(
                request, "insufficient", "source_capped", source="postgres", max_rows=MAX_ROWS,
            )
        try:
            pg_events: list[TapeRow] = []
            for row in pg_rows:
                available = int(row["captured_at_ms"])
                event = _checked_event(
                    row["payload"], self.scope,
                    row_update_id=int(row["update_id"]),
                    row_exchange_ms=int(row["exchange_ts_ms"]),
                    row_received_ms=int(row["received_ts_ms"]),
                    row_quality=row["source_quality"],
                    available_at_ms=available,
                )
                pg_events.append(TapeRow(event, available))
        except (ScenarioInputError, TypeError, ValueError, KeyError) as exc:
            code = getattr(exc, "code", "tape_integrity_failed")
            return _refusal_envelope(request, "error", "source_unavailable",
                                     source="postgres", detail=code)
        try:
            redis_rows, redis_capped, redis_summary = await self._read_redis(
                start_ms=start_ms, end_ms=read_at_ms,
            )
        except ScenarioInputError as exc:
            status = "refused" if exc.code.startswith("capture_") else "error"
            return _refusal_envelope(request, status, exc.code, source=exc.source)
        except Exception as exc:  # noqa: BLE001
            log.warning("scenario redis source unavailable: %s", type(exc).__name__)
            return _refusal_envelope(request, "error", "source_unavailable", source="redis")
        if redis_capped:
            return _refusal_envelope(
                request, "insufficient", "source_capped", source="redis", max_rows=MAX_ROWS,
            )
        frame_start_ms = start_ms - FRAME_CONTEXT_MS
        pg_slice = TapeSlice(
            kind="postgres", cutoff_ms=read_at_ms,
            watermark=f"read_at_ms={read_at_ms};rows={len(pg_events)}",
            rows=tuple(pg_events), capped=False,
        )
        redis_slice = TapeSlice(
            kind="redis", cutoff_ms=read_at_ms,
            watermark=f"read_at_ms={read_at_ms};rows={len(redis_rows)}",
            rows=tuple(redis_rows), capped=False,
        )
        try:
            tick = registered_tick_evidence(self.scope)
            frame = freeze_frame(
                scope=self.scope, read_at_ms=read_at_ms, start_ms=frame_start_ms,
                tick=tick, slices=(pg_slice, redis_slice), offline_fixture=False,
            )
        except FrameError as exc:
            return _refusal_envelope(
                request, "error", "tape_integrity_failed", detail=exc.code,
            )
        except (ValueError, ArithmeticError):
            return _refusal_envelope(request, "error", "tape_integrity_failed")
        attestation = LiveAttestation(
            scope=self.scope, window_start_ms=start_ms, window_end_ms=read_at_ms,
            read_at_ms=read_at_ms, continuity_policy=str(
                proof.get("policy_version") or CONTINUITY_POLICY_VERSION
            ),
            findings=tuple(str(item) for item in (proof.get("findings") or [])),
        )
        from market_service.market_calculation.registry import evaluate

        result = evaluate(request, FrozenInputs(frame), live_attestation=attestation)
        if result.status in ("ok", "insufficient", "refused"):
            coverage = dict(result.coverage)
            coverage.update({
                "live_read_at_ms": read_at_ms,
                "redis_capture": redis_summary,
                "postgres_window": {
                    "rows": len(pg_rows), "proven_from_ms": start_ms,
                    "proven_through_ms": read_at_ms,
                },
            })
            result = replace(result, coverage=coverage)
        return result


def _scenario_pg_dsn() -> tuple[str, str]:
    from market_service.commands.scenario_reader_role import (
        PASSWORD_FILE_ENV, PASSWORD_ENV, reader_password,
    )

    pg_url = os.environ.get("SCENARIO_DATABASE_URL", "").strip()
    if not pg_url:
        raise ValueError("SCENARIO_DATABASE_URL is required")
    parsed = urlsplit(pg_url)
    if (parsed.scheme not in ("postgresql", "postgres")
            or unquote(parsed.username or "") != "scenario_ro"
            or parsed.password is not None
            or any(name in {"user", "password"} or name.startswith("ssl")
                   for name, _ in parse_qsl(parsed.query, keep_blank_values=True))):
        raise ValueError("SCENARIO_DATABASE_URL must name the passwordless scenario_ro role")
    # Only the file-backed route is valid for the service. The helper also
    # validates the explicit SOLUSDT/futures deployment scope.
    if PASSWORD_ENV in os.environ or PASSWORD_FILE_ENV not in os.environ:
        raise ValueError("scenario service requires file-backed Postgres reader credentials")
    return pg_url, reader_password()


async def create_evaluator_from_env() -> tuple[Redis, asyncpg.Pool, LiveScenarioEvaluator]:
    """Create authenticated reader clients, verify them, then return the evaluator."""
    scope = capture_scope(
        os.environ.get("SCENARIO_CAPTURE_SYMBOL", ""),
        os.environ.get("SCENARIO_CAPTURE_VENUE", ""),
    )
    if scope != PILOT_SCOPE:
        raise ValueError("scenario service is configured for SOLUSDT/futures only")
    redis_url = os.environ.get("SCENARIO_REDIS_URL", "").strip()
    if not redis_url:
        raise ValueError("SCENARIO_REDIS_URL is required")
    scenario_password_file = os.environ.get("REDIS_SCENARIO_READER_PASSWORD_FILE", "").strip()
    if not scenario_password_file:
        raise ValueError("REDIS_SCENARIO_READER_PASSWORD_FILE is required")
    redis_password = redis_password_options(redis_url, scenario_reader=True)["password"]
    redis = Redis.from_url(redis_url, decode_responses=True, password=redis_password)
    pg_url, password = _scenario_pg_dsn()
    pool = await asyncpg.create_pool(dsn=pg_url, password=password, min_size=1, max_size=4)
    evaluator = LiveScenarioEvaluator(
        redis=redis, postgres=pool, scope=scope,
        redis_prefix=os.environ.get("REDIS_KEY_PREFIX", "marketflow"),
    )
    try:
        await evaluator.verify_startup()
    except Exception:
        await pool.close()
        await redis.aclose()
        raise
    return redis, pool, evaluator
