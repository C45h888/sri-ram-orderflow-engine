"""Fixture-only coverage of the standalone Stage 2A fit publisher."""

from __future__ import annotations

import asyncio
import io
import json
import unittest
from contextlib import asynccontextmanager, redirect_stdout
from copy import deepcopy
from decimal import Decimal
from unittest.mock import patch

from market_service.commands import fit_evidence as cli
from market_service.microstructure import (
    assemble_evidence,
    event_contribution,
    replay_events_from_payloads,
    replay_intervals,
)
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.runtime.scope import Scope
from tests._queue_tape import queue_tape


SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_010_000


def _tape(
    count: int = 65, *, base: int = BASE, step_ms: int = 10_000, degraded_at: int | None = None,
) -> list[dict]:
    def quote(index: int) -> BestQuoteState:
        ts = base + index * step_ms
        bid = Decimal("100.00") + Decimal("0.10") * (index % 7)
        return BestQuoteState(
            SCOPE.symbol, SCOPE.venue, 1_000 + index, ts, ts + 100,
            bid, Decimal(2 + (index * 3) % 7), bid + Decimal("0.10"), Decimal(3 + index % 5),
        )

    rows = []
    for i in range(count):
        prev, curr = quote(i - 1), quote(i)
        quality = "bootstrap" if i == degraded_at else "exact_feed"
        rows.append(OrderBookEvent(prev, curr, event_contribution(prev, curr), quality).to_dict())
    return rows


class _Postgres:
    def __init__(self, trace: list):
        self.trace = trace
        self.rows = {}
        self.fail_read = self.fail_insert = self.false_conflict = False

    async def insert_microstructure_evidence(self, evidence):
        tag = (evidence["symbol"], evidence["venue"], evidence["evidence_id"])
        self.trace.append(("postgres_insert", *tag))
        if self.fail_insert:
            raise ConnectionError("fixture failure")
        if tag in self.rows or self.false_conflict:
            return False
        self.rows[tag] = deepcopy(evidence)
        return True

    async def read_microstructure_evidence(self, symbol, venue, evidence_id=None):
        self.trace.append(("postgres_read", symbol, venue, evidence_id))
        if self.fail_read:
            raise ConnectionError("fixture failure")
        # Deliberately match the legacy PG boundary's falsey-ID latest behavior.
        if evidence_id:
            return deepcopy(self.rows.get((symbol, venue, evidence_id)))
        rows = [value for key, value in self.rows.items() if key[:2] == (symbol, venue)]
        return deepcopy(max(rows, key=lambda row: row["window_end_ms"], default=None))


class _Redis:
    def __init__(self, trace: list):
        self.trace = trace
        self.redis = self
        self.capture = {**SCOPE.to_state(), "state": "running", "sequence_gaps": 8, "reconnects": 3}
        self.tape = _tape()
        self.transitions = []
        self.latest = {}
        self.fail_eval = self.fail_transitions = False
        self.before_compare = None

    async def read(self, namespace, *, ids, count=None, newest_first=True):
        self.trace.append(("redis_read", namespace, ids, count, newest_first))
        if namespace == "micro.status":
            return deepcopy(self.capture)
        if namespace == "micro.evidence":
            raw = self.latest.get(self.key(namespace, **ids))
            return json.loads(raw) if raw is not None else None
        if namespace == "micro.status.events" and self.fail_transitions:
            raise ConnectionError("fixture failure")
        assert namespace in ("micro.events", "micro.status.events") and count is not None
        rows = self.tape if namespace == "micro.events" else self.transitions
        return deepcopy((rows[::-1] if newest_first else rows)[:count])

    def _contract(self, namespace, payload):
        assert namespace == "micro.evidence" and payload["schema_version"] == 1
        return payload

    @staticmethod
    def key(namespace, **ids):
        return f"test:{namespace}:{ids['venue']}:{ids['symbol']}"

    async def eval(self, script, keys, key, body, finish, anchor, evidence_id, symbol, venue):
        assert script == cli._COMPARE_AND_PROJECT and keys == 1
        self.trace.append(("redis_eval", key, evidence_id))
        assert key == self.key("micro.evidence", symbol=symbol, venue=venue)
        if self.fail_eval:
            raise ConnectionError("fixture failure")
        if self.before_compare:
            await self.before_compare(evidence_id)
        current = self.latest.get(key)
        # The fake models one atomic server operation, with no separate
        # GET/SET API exposed to the command. It does not execute Lua.
        if current is not None:
            if current == body:
                return 2
            try:
                row = json.loads(current)
                old_id = row["evidence_id"]
                rank = (row["window_end_ms"], row["generated_at_ms"], old_id)
            except (ValueError, KeyError, TypeError):
                return -1
            if (row.get("symbol"), row.get("venue")) != (symbol, venue):
                return -1
            if any(type(ts) is not int or not 0 < ts < 2**53 for ts in rank[:2]):
                return -1
            if old_id != evidence_id and rank > (finish, anchor, evidence_id):
                return 0
        self.latest[key] = body
        return 1


class FitEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.trace = []
        self.redis = _Redis(self.trace)
        self.postgres = _Postgres(self.trace)

        @asynccontextmanager
        async def open_redis():
            self.trace.append(("redis_open",))
            yield self.redis

        @asynccontextmanager
        async def open_postgres():
            self.trace.append(("postgres_open",))
            yield self.postgres

        for ctx in (
            patch.dict(cli.os.environ, {}, clear=True),
            patch.object(cli, "_open_redis", open_redis),
            patch.object(cli, "_open_postgres", open_postgres),
        ):
            ctx.start()
            self.addCleanup(ctx.stop)

    def call(self, command, *flags, symbol="solusdt", venue="Perps"):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main([command, symbol, "--venue", venue, *flags])
        return code, json.loads(out.getvalue())

    def operations(self):
        return [op[0] for op in self.trace]

    def test_clean_tape_fit_preserves_math_without_certifying_continuity(self):
        code, result = self.call("fit", "--tick-size", "0.01", "--fit-window", "15")
        self.assertEqual(code, 0)
        evidence = result["evidence"]
        coverage = evidence["coverage"]
        self.assertEqual((evidence["symbol"], evidence["venue"], evidence["tick_size"]),
                         ("SOLUSDT", "futures", "0.01"))
        self.assertEqual(coverage["continuity"], "unproved")
        self.assertFalse(coverage["route_b_eligible"])
        self.assertFalse(coverage["live_eligible"])
        self.assertFalse(coverage["requested_start_observed"])
        self.assertEqual(coverage["capture_sequence_gaps"], 8)  # telemetry only
        self.assertEqual(coverage["intervals_degraded"], 0)
        self.assertEqual(evidence["depth_scaling_fit"]["status"], "insufficient")
        events, _ = replay_events_from_payloads(self.redis.tape)
        anchor = events[-1].current.exchange_ts_ms
        baseline = assemble_evidence(
            replay_intervals(events, interval_ms=10_000)[:-1], **SCOPE.to_state(),
            interval_seconds=10, tick_size=Decimal("0.01"), evidence_id="baseline",
            generated_at_ms=anchor, events=events,
        ).to_dict()
        self.assertEqual(evidence["window_end_ms"], anchor)
        self.assertEqual(evidence["price_impact_fit"], baseline["price_impact_fit"])
        self.assertEqual(evidence["sensitivity_fit"], baseline["sensitivity_fit"])
        events_read = ("redis_read", "micro.events", SCOPE.to_state(), cli.EVENT_LIMIT + 1, True)
        self.assertIn(events_read, self.trace)
        self.assertLess(self.operations().index("postgres_insert"), self.operations().index("redis_eval"))

    def test_distinct_queue_fits_survive_publication_and_exact_recovery(self):
        published = []
        for scale in (1, 2):
            events = queue_tape(scale, base=BASE, **SCOPE.to_state())
            self.redis.tape = [event.to_dict() for event in events]
            code, result = self.call("fit")
            self.assertEqual(code, 0, result)
            self.assertEqual(result["postgres_status"], "inserted")
            published.append(result["evidence"])
        first, second = published
        self.assertEqual(first["price_impact_fit"], second["price_impact_fit"])
        self.assertEqual([Decimal(row["sensitivity_fit"]["beta"]) for row in published],
                         [Decimal(1), Decimal("0.5")])
        self.assertNotEqual(first["evidence_id"], second["evidence_id"])
        self.assertEqual(len(self.postgres.rows), 2)
        self.redis.tape = []
        for row in published:
            code, recovered = self.call("recover", "--evidence-id", row["evidence_id"])
            self.assertEqual(code, 0)
            self.assertEqual(recovered["evidence"], row)

    def test_alternative_intervals_windows_and_configured_capture(self):
        with patch.dict(cli.os.environ, {
            "SYMBOLS": "BTCUSDT", "POLL_SYMBOLS": "BTCUSDT",
            "MICROSTRUCTURE_SYMBOL": "ETHUSDT", "MICROSTRUCTURE_VENUE": "spot",
            "OPERATOR_CAPTURE_SYMBOL": "solusdt", "OPERATOR_CAPTURE_VENUE": "UsDm",
        }):
            for interval, window in ((15, 30), (30, 60)):
                code, result = self.call("fit", "--interval", str(interval), "--fit-window", str(window))
                self.assertEqual(code, 0)
                self.assertEqual(result["evidence"]["interval_seconds"], interval)
            self.trace.clear()
            code, result = self.call("fit", symbol="ETHUSDT", venue="spot")
            self.assertEqual((code, result["reason"]), (2, "outside_capture_scope"))
            self.assertEqual(self.trace, [])
        with patch.dict(cli.os.environ, {"MICROSTRUCTURE_SYMBOL": "ETHUSDT", "MICROSTRUCTURE_VENUE": "spot"}):
            code, result = self.call("fit")
            self.assertEqual((code, result["capture_scope"]), (2, {"symbol": "ETHUSDT", "venue": "spot"}))

    def test_invalid_inputs_and_tick_mismatch_do_not_access_stores(self):
        for option, value, reason in (
            ("--interval", "11", "invalid_arguments"), ("--fit-window", "5", "invalid_arguments"),
            ("--tick-size", "", "invalid_tick"), ("--tick-size", "NaN", "invalid_tick"),
            ("--tick-size", "Infinity", "invalid_tick"), ("--tick-size", "0.10", "tick_mismatch"),
        ):
            with self.subTest(option=option, value=value):
                code, result = self.call("fit", option, value)
                self.assertEqual((code, result["reason"]), (2, reason))
        code, result = self.call("fit", venue="wrong")
        self.assertEqual((code, result["reason"]), (2, "invalid_scope"))
        self.assertEqual(self.trace, [])

    def test_scoped_status_and_event_payloads(self):
        self.redis.capture = None
        code, result = self.call("fit")
        self.assertEqual((code, result["reason"]), (3, "missing_capture_status"))
        self.redis.capture = {**SCOPE.to_state(), "state": "running", "venue": "spot"}
        code, result = self.call("fit")
        self.assertEqual((code, result["reason"]), (1, "capture_status_scope_mismatch"))
        self.redis.capture = {**SCOPE.to_state(), "state": "stopped"}
        code, result = self.call("fit")
        self.assertEqual((code, result["reason"]), (3, "capture_not_established"))
        self.redis.capture = {**SCOPE.to_state(), "state": "running"}
        self.redis.tape[-1]["previous"]["symbol"] = "BTCUSDT"
        code, result = self.call("fit")
        self.assertEqual((code, result["reason"]), (1, "tape_scope_mismatch"))
        self.assertNotIn("postgres_insert", self.operations())

    def test_thin_empty_closed_intervals_and_cap_are_explicit(self):
        for rows, reason in (
            ([], "empty_event_tape"),
            (_tape(1), "thin_event_tape"),
            (_tape(2, step_ms=10), "no_usable_closed_intervals"),
        ):
            with self.subTest(reason=reason):
                self.redis.tape = rows
                code, result = self.call("fit")
                self.assertEqual((code, result["reason"]), (3, reason))
        with patch.object(cli, "EVENT_LIMIT", 3):
            self.redis.tape = _tape(4)
            code, result = self.call("fit")
            self.assertEqual((code, result["reason"]), (3, "event_cap_in_window"))
            self.assertTrue(result["coverage"]["event_row_limit_hit"])
            self.assertIn(("redis_read", "micro.events", SCOPE.to_state(), 4, True), self.trace)
        self.assertNotIn("postgres_insert", self.operations())

        self.redis.tape = _tape(3)
        code, result = self.call("fit")
        self.assertEqual((code, result["evidence"]["status"]), (0, "insufficient"))

    def test_only_observed_negative_quality_filters_intervals(self):
        self.redis.tape = _tape(7, degraded_at=2)
        self.redis.transitions = [{**SCOPE.to_state(), "state": "gap", "updated_at_ms": BASE + 35_000}]
        code, result = self.call("fit")
        self.assertEqual(code, 0)
        coverage = result["evidence"]["coverage"]
        self.assertEqual(coverage["mapped_degraded_status_points"], 1)
        self.assertEqual(coverage["intervals_degraded"], 3)
        self.assertEqual(coverage["intervals_used"], 3)
        self.assertEqual(coverage["continuity"], "unproved")
        self.redis.fail_transitions = True
        self.redis.tape[3]["previous"]["ask_qty"] = "10"
        code, result = self.call("fit")
        self.assertEqual(code, 0)
        coverage = result["evidence"]["coverage"]
        self.assertIsNone(coverage["status_transitions_read"])
        self.assertEqual(coverage["quote_breaks"], 1)
        self.assertEqual(coverage["intervals_degraded"], 2)

    def test_postgres_failure_never_attempts_projection(self):
        self.postgres.fail_insert = True
        code, result = self.call("fit")
        self.assertEqual((code, result["reason"]), (1, "postgres_insert_failed"))
        self.assertEqual(result["persisted"], {"postgres": None, "redis": False})
        self.assertNotIn("redis_eval", self.operations())
        self.postgres.fail_insert = False
        self.postgres.false_conflict = True
        code, result = self.call("fit")
        self.assertEqual((code, result["reason"]), (1, "missing_conflict_row"))
        self.assertNotIn("redis_eval", self.operations())

    def test_conflict_uses_durable_payload_when_coverage_changes(self):
        code, first = self.call("fit")
        self.assertEqual(code, 0)
        self.redis.capture["reconnects"] += 1
        self.trace.clear()
        code, repeat = self.call("fit")
        self.assertEqual(code, 0)
        self.assertEqual(repeat["postgres_status"], "already_present")
        self.assertEqual(repeat["redis_status"], "unchanged")
        self.assertEqual(repeat["evidence"], first["evidence"])
        self.assertIn(("postgres_read", "SOLUSDT", "futures", first["evidence_id"]), self.trace)

        # A mistaken same-ID copy is corrected from the immutable durable row.
        key = self.redis.key("micro.evidence", **SCOPE.to_state())
        changed = deepcopy(first["evidence"])
        changed["coverage"]["capture_reconnects"] = 123
        self.redis.latest[key] = json.dumps(changed)
        code, recovered = self.call("recover", "--evidence-id", first["evidence_id"])
        self.assertEqual((code, recovered["redis_status"]), (0, "updated"))
        self.assertEqual(json.loads(self.redis.latest[key]), first["evidence"])

    def test_redis_failure_keeps_durable_evidence_and_recovery_needs_no_tape(self):
        self.redis.fail_eval = True
        code, failed = self.call("fit")
        evidence_id = failed["evidence_id"]
        self.assertEqual((code, failed["reason"]), (1, "redis_projection_failed"))
        self.assertTrue(failed["recoverable"])
        self.assertEqual(failed["persisted"], {"postgres": True, "redis": None})
        self.redis.fail_eval = False
        self.redis.capture, self.redis.tape = None, []
        self.trace.clear()
        code, exact = self.call("evidence", "--evidence-id", evidence_id)
        self.assertEqual((code, exact["source"], exact["evidence"]), (0, "postgres", failed["evidence"]))
        self.assertNotIn("redis_open", self.operations())
        self.trace.clear()
        code, restored = self.call("recover", "--evidence-id", evidence_id)
        self.assertEqual((code, restored["redis_status"], restored["evidence"]),
                         (0, "updated", failed["evidence"]))
        self.assertNotIn("redis_read", self.operations())
        self.assertNotIn("postgres_insert", self.operations())

        self.redis.tape = _tape(base=BASE + 10_000)
        self.redis.capture = {**SCOPE.to_state(), "state": "running"}
        code, newer = self.call("fit")
        self.assertEqual(code, 0)
        code, stale = self.call("recover", "--evidence-id", evidence_id)
        self.assertEqual((code, stale["redis_status"]), (0, "kept_newer"))
        self.assertFalse(stale["persisted"]["redis"])
        current = json.loads(self.redis.latest[self.redis.key("micro.evidence", **SCOPE.to_state())])
        self.assertEqual(current["evidence_id"], newer["evidence_id"])

    def test_exact_miss_and_invalid_id_cannot_fall_through_to_latest(self):
        self.assertEqual(self.call("fit")[0], 0)
        self.trace.clear()
        code, missing = self.call("evidence", "--evidence-id", "wrong-id")
        self.assertEqual((code, missing["status"], missing["mode"], missing["evidence"]),
                         (3, "not_found", "exact", None))
        self.assertEqual(self.trace, [("postgres_open",), ("postgres_read", "SOLUSDT", "futures", "wrong-id")])
        self.trace.clear()
        for argv in (("--evidence-id", ""), ("--evidence-id", "  "),
                     ("--evidence-id", "exact", "--latest"),
                     ("--evidence-id", "exact", "--redis-fallback"), ()):
            self.assertEqual(self.call("evidence", *argv)[0], 2)
        self.assertEqual(self.call("recover", "--evidence-id", " ")[0], 2)
        self.assertEqual(self.trace, [])
        code, recover_miss = self.call("recover", "--evidence-id", "wrong-id")
        self.assertEqual((code, recover_miss["status"], recover_miss["evidence"]), (3, "not_found", None))
        self.assertNotIn("redis_open", self.operations())

    def test_latest_fallback_only_after_an_explicit_durable_miss(self):
        code, first = self.call("fit")
        self.assertEqual(code, 0)
        self.trace.clear()
        code, found = self.call("evidence", "--latest", "--redis-fallback")
        self.assertEqual((code, found["source"]), (0, "postgres"))
        self.assertFalse(found["redis_fallback_checked"])
        self.assertNotIn("redis_open", self.operations())
        self.postgres.rows.clear()
        code, missing = self.call("evidence", "--latest")
        self.assertEqual((code, missing["status"], missing["source"]), (3, "not_found", None))
        code, fallback = self.call("evidence", "--latest", "--redis-fallback")
        self.assertEqual((code, fallback["source"], fallback["evidence"]), (0, "redis_projection", first["evidence"]))
        self.assertFalse(fallback["postgres_found"])
        self.assertTrue(fallback["redis_fallback_checked"])
        self.redis.latest.clear()
        code, missing = self.call("evidence", "--latest", "--redis-fallback")
        self.assertEqual((code, missing["status"], missing["evidence"]), (3, "not_found", None))
        self.assertTrue(missing["redis_fallback_checked"])
        self.postgres.fail_read = True
        self.trace.clear()
        code, error = self.call("evidence", "--latest", "--redis-fallback")
        self.assertEqual((code, error["reason"]), (1, "postgres_read_failed"))
        self.assertNotIn("redis_open", self.operations())


class ProjectionConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def test_older_projection_awaiting_redis_cannot_overwrite_newer(self):
        redis = _Redis([])
        started, release = asyncio.Event(), asyncio.Event()

        async def before_compare(evidence_id):
            if evidence_id == "old":
                started.set()
                await release.wait()

        redis.before_compare = before_compare
        old = {**SCOPE.to_state(), "schema_version": 1, "evidence_id": "old",
               "window_end_ms": BASE, "generated_at_ms": BASE}
        new = {**old, "evidence_id": "new", "window_end_ms": BASE + 1, "generated_at_ms": BASE + 1}
        task = asyncio.create_task(cli._publication_result(redis, SCOPE, old, "inserted"))
        await asyncio.wait_for(started.wait(), 2)
        try:
            self.assertEqual((await cli._publication_result(redis, SCOPE, new, "inserted"))["redis_status"], "updated")
        finally:
            release.set()
        self.assertEqual((await task)["redis_status"], "kept_newer")
        self.assertEqual(await redis.read("micro.evidence", ids=SCOPE.to_state()), new)


if __name__ == "__main__":
    unittest.main()
