"""Stage 2C continuity proof, capture persistence wiring and probe series."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from market_service.microstructure.capture import (
    BinanceSpotDepthCapture, MicrostructureSettings,
)
from market_service.microstructure.continuity import (
    CONTINUITY_EVIDENCE_VERSION, CONTINUITY_POLICY_VERSION, DEFAULT_POLICY,
    required_ofi_buckets, verify_continuity,
)
from market_service.microstructure.contracts import DepthDelta
from market_service.microstructure.orderbook import OrderBookReconstructor
from market_service.runtime import history
from market_service.runtime.postgres_store import PostgresRuntimeStore

from .test_stage2_capture_coverage import NOW, SCOPE, START, _clean_evidence


def _proof(evidence=None, *, interval_ms=10_000, start=START, end=NOW):
    return verify_continuity(
        scope=SCOPE, start_ms=start, end_ms=end, read_at_ms=end,
        interval_ms=interval_ms, evidence=_clean_evidence() if evidence is None else evidence,
    )


class ContinuityProofTests(unittest.TestCase):
    def test_clean_segment_proves_and_counts_closed_buckets(self):
        result = _proof()
        self.assertEqual((result["status"], result["live_eligible"]), ("proven", True))
        self.assertEqual(result["proven_continuous_from_ms"], START)
        self.assertEqual(result["proven_through_ms"], NOW)
        self.assertEqual(result["findings"], [])
        self.assertEqual(result["policy_version"], CONTINUITY_POLICY_VERSION)
        self.assertEqual(result["eligible_closed_buckets"],
                         {"10": 180, "15": 119, "30": 59})
        self.assertEqual(required_ofi_buckets("15m", 10), 119)
        self.assertIsNone(required_ofi_buckets("15m", 20))

    def test_legacy_or_missing_evidence_is_unknown_not_zero(self):
        result = _proof({"db_now_ms": NOW, "segments": [], "transitions": [],
                         "transitions_capped": False})
        self.assertEqual((result["status"], result["live_eligible"]), ("unknown", False))
        self.assertIn("capture_segment_missing", result["findings"])
        self.assertIsNone(result["eligible_closed_windows"])
        self.assertIsNone(result["proven_continuous_from_ms"])
        self.assertIsNone(result["eligible_closed_buckets"]["10"])

    def test_boundary_before_window_start_is_not_proven(self):
        evidence = _clean_evidence()
        evidence["segments"][0]["start_exchange_ts_ms"] = START + 1
        result = _proof(evidence)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("window_starts_before_segment", result["findings"])
        self.assertIsNone(result["eligible_closed_windows"])

    def test_non_exact_quote_or_relation_gap_degrades(self):
        evidence = _clean_evidence()
        evidence["segment_quote"]["stats"]["bad_window_quality"] = 1
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("non_exact_quote_quality", result["findings"])

        evidence = _clean_evidence()
        evidence["link"]["missing_quote"] = 1
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("frame_quote_link_broken", result["findings"])

    def test_raw_chain_and_update_id_gaps_are_checked_not_quote_ids(self):
        evidence = _clean_evidence()
        evidence["segment_frames"]["pu_mismatch"] = 1
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("raw_frame_chain_invalid", result["findings"])

        evidence = _clean_evidence()
        evidence["segment_frames"]["seq_break"] = 1
        result = _proof(evidence)
        self.assertIn("raw_frame_sequence_gap", result["findings"])

        # A higher update id with contiguous quote_seq/links is legal: best
        # quotes may skip update ids when BBO did not change.
        evidence = _clean_evidence()
        evidence["segment_quote"]["predecessor"]["update_id"] = 199
        self.assertEqual(_proof(evidence)["status"], "proven")

    def test_quality_transitions_and_watermarks_gate_proof(self):
        evidence = _clean_evidence()
        evidence["transitions"][0]["to_state"] = "gap"
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("capture_not_running", result["findings"])
        self.assertIn("non_running_transition_observed", result["findings"])

        evidence = _clean_evidence()
        evidence["transitions"].append({
            "transition_seq": 2, "segment_id": "seg-1", "writer_session_id": "session-1",
            "observer_at_ms": START + 1_000, "recorded_at_ms": START + 1_000,
            "from_state": "running", "to_state": "gap", "error_code": None,
        })
        evidence["transitions"][0]["to_state"] = "connected"
        evidence["transitions"][0]["from_state"] = None
        result = _proof(evidence)
        self.assertIn("non_running_transition_observed", result["findings"])

        evidence = _clean_evidence()
        evidence["segments"][0]["state"] = "closed"
        evidence["segments"][0]["close_reason"] = "gap"
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("capture_not_running", result["findings"])
        self.assertIn("capture_closed_gap", result["findings"])

    def test_restart_boundary_does_not_poison_the_new_segment(self):
        evidence = _clean_evidence()
        evidence["transitions"] = [
            {"transition_seq": 1, "segment_id": "old-seg",
             "writer_session_id": "old-session", "observer_at_ms": START - 5_000,
             "recorded_at_ms": START - 5_000, "from_state": None, "to_state": "running",
             "error_code": None},
            {"transition_seq": 2, "segment_id": None, "writer_session_id": "session-1",
             "observer_at_ms": START - 2_000, "recorded_at_ms": START - 2_000,
             "from_state": None, "to_state": "starting", "error_code": None},
            {"transition_seq": 3, "segment_id": None, "writer_session_id": "session-1",
             "observer_at_ms": START - 1_500, "recorded_at_ms": START - 1_500,
             "from_state": "starting", "to_state": "connected", "error_code": None},
            {"transition_seq": 4, "segment_id": "seg-1", "writer_session_id": "session-1",
             "observer_at_ms": START - 1_000, "recorded_at_ms": START - 1_000,
             "from_state": "connected", "to_state": "running", "error_code": None},
        ]
        result = _proof(evidence)
        self.assertEqual(result["status"], "proven", result["findings"])

    def test_clock_skew_retention_and_predecessor_bounds(self):
        evidence = _clean_evidence()
        evidence["db_now_ms"] = NOW + DEFAULT_POLICY.max_clock_skew_ms + 1
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("reader_clock_skew", result["findings"])

        evidence = _clean_evidence()
        evidence["segments"][0]["committed_at_ms"] = NOW - DEFAULT_POLICY.max_commit_lag_ms - 1
        result = _proof(evidence)
        self.assertIn("capture_commit_stale", result["findings"])

        evidence = _clean_evidence()
        evidence["segment_quote"]["predecessor"]["source_quality"] = "bootstrap"
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("predecessor_quote_not_exact", result["findings"])

        evidence = _clean_evidence()
        evidence["segment_quote"]["predecessor"] = None
        result = _proof(evidence)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("predecessor_quote_missing", result["findings"])

        evidence = _clean_evidence()
        evidence["segment_frames"]["max_receive_lag_ms"] = DEFAULT_POLICY.max_observed_latency_ms + 1
        result = _proof(evidence)
        self.assertIn("transport_lag_exceeded", result["findings"])

    def test_window_bounded_proof_at_representative_rate(self):
        """A 20-minute window deep inside a long segment proves without the
        whole-segment rescan: 4,000 committed quotes/frames exist, the window
        covers the last 1,200 seeded by the predecessor at seq 2,800."""
        evidence = _clean_evidence()
        segment = evidence["segments"][0]
        segment["last_quote_seq"] = 4_000
        segment["last_raw_seq"] = 4_000
        evidence["segment_quote"]["stats"] = {
            "count": 1_200, "min_seq": 2_801, "max_seq": 4_000,
            "bad_window_quality": 0, "order_break": 0,
        }
        evidence["segment_quote"]["predecessor"] = {
            "quote_seq": 2_800, "frame_seq": 2_800, "update_id": 90_000,
            "exchange_ts_ms": START - 50, "received_ts_ms": START - 40,
            "source_quality": "exact_feed",
        }
        evidence["segment_frames"] = {
            "count": 1_200, "min_seq": 2_801, "max_seq": 4_000, "seq_break": 0,
            "book_chain_break": 0, "pu_mismatch": 0, "bridge_boundary_bad": 0,
            "spot_missed": 0, "invalid_range": 0, "advanced_after_mismatch": 0,
            "max_receive_lag_ms": 10, "min_receive_lag_ms": 0,
        }
        result = _proof(evidence)
        self.assertEqual((result["status"], result["live_eligible"]), ("proven", True),
                         result["findings"])

    def test_pair_wide_transition_history_cannot_degrade_clean_segment(self):
        """Transitions are read per segment: historical segments may hold
        hundreds of rows, the current segment's own clean chain is complete,
        and the cap flag is only for this segment's own truncation."""
        evidence = _clean_evidence()
        evidence["transitions"] = [
            {"transition_seq": 900, "segment_id": "seg-1",
             "writer_session_id": "session-1", "observer_at_ms": START - 1_000,
             "recorded_at_ms": START - 1_000, "from_state": "connected",
             "to_state": "running", "error_code": None},
        ]
        result = _proof(evidence)
        self.assertEqual(result["status"], "proven", result["findings"])

        evidence["transitions_capped"] = True
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("transition_history_capped", result["findings"])

    def test_evidence_version_and_window_bound_gates(self):
        evidence = _clean_evidence()
        del evidence["evidence_version"]
        result = _proof(evidence)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("continuity_evidence_malformed", result["findings"])

        evidence = _clean_evidence()
        evidence["window"]["proof_end_ms"] = NOW - 1
        result = _proof(evidence)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("continuity_evidence_malformed", result["findings"])

        evidence = _clean_evidence()
        evidence["window"] = "stale-reader"
        result = _proof(evidence)
        self.assertIn("continuity_evidence_malformed", result["findings"])

    def test_pruned_history_window_fails_closed(self):
        """Retention pruned the prefix: the window's predecessor is gone and
        the window is unprovable (unknown), never silently accepted."""
        evidence = _clean_evidence()
        evidence["segment_quote"]["predecessor"] = None
        result = _proof(evidence)
        self.assertEqual(result["status"], "unknown")
        self.assertIn("predecessor_quote_missing", result["findings"])

    def test_watermark_chain_gap_degrades(self):
        evidence = _clean_evidence()
        evidence["segment_quote"]["stats"]["max_seq"] = 1
        result = _proof(evidence)
        self.assertEqual(result["status"], "degraded")
        self.assertIn("quote_sequence_gap", result["findings"])

        evidence = _clean_evidence()
        evidence["segment_frames"]["max_seq"] = 4
        result = _proof(evidence)
        self.assertIn("raw_frame_sequence_gap", result["findings"])

        # Watermark beyond the window end: no chain requirement past it.
        evidence = _clean_evidence()
        evidence["segments"][0]["committed_exchange_ts_ms"] = NOW + 30_000
        evidence["window"]["proof_end_ms"] = NOW
        result = _proof(evidence)
        self.assertEqual(result["status"], "proven", result["findings"])

    def test_empty_quote_window_is_not_a_sequence_break(self):
        """A frozen best quote commits frames without quotes: an empty
        in-window quote set carries no sequence finding of its own."""
        evidence = _clean_evidence()
        evidence["segment_quote"]["stats"] = {
            "count": 0, "min_seq": 0, "max_seq": 0,
            "bad_window_quality": 0, "order_break": 0,
        }
        result = _proof(evidence)
        self.assertEqual(result["status"], "proven", result["findings"])


class FakeCaptureStore:
    def __init__(self):
        self.published = []

    async def publish(self, namespace, payload, *, ids=None, maxlen=None):
        self.published.append((namespace, payload))
        return "1-0"

    async def close(self):
        pass


class FakeContinuityTape:
    def __init__(self):
        self.opened = []
        self.closed = []
        self.commits = []
        self.transitions = []
        self.prunes = []
        self.fail_commit = False

    async def open_capture_segment(self, scope, **kwargs):
        self.opened.append(kwargs)
        return {"segment_id": "seg-test", "segment_seq": 1}

    async def close_capture_segment(self, scope, segment_id, **kwargs):
        self.closed.append((segment_id, kwargs))
        return True

    async def commit_capture_frame(self, scope, segment_id, **kwargs):
        if self.fail_commit:
            raise RuntimeError("db down")
        self.commits.append((segment_id, kwargs))
        return {"raw_seq": len(self.commits), "quote_seq": len(self.commits)}

    async def insert_capture_transition(self, scope, **kwargs):
        self.transitions.append(kwargs)
        return {"transition_seq": len(self.transitions), "recorded_at_ms": kwargs["observer_at_ms"]}

    async def prune_capture_retention(self, scope, **kwargs):
        self.prunes.append(kwargs)
        return {"tape_rows": 1, "frame_rows": 1, "transition_rows": 0, "segment_rows": 0}


class CaptureContinuityWriterTests(unittest.TestCase):
    def _capture(self):
        capture = BinanceSpotDepthCapture(MicrostructureSettings(
            redis_url="redis://unused", redis_prefix="test", symbol="SOLUSDT",
            venue="futures", tape_postgres=True,
        ))
        capture.store = FakeCaptureStore()
        capture.telemetry = None
        capture._telemetry_kernel = lambda: None
        tape = FakeContinuityTape()
        capture._durable_tape = AsyncMock(return_value=tape)
        return capture, tape

    def _delta(self, U, u, pu, qty, ts):
        return DepthDelta.from_binance(
            {"s": "SOLUSDT", "U": U, "u": u, "pu": pu, "E": ts,
             "b": [["100", qty]]},
            venue="futures", received_ts_ms=ts,
        )

    def test_segment_open_commit_and_failure_rotation(self):
        capture, tape = self._capture()
        capture._book = OrderBookReconstructor("SOLUSDT", "futures")
        capture._book.bootstrap(
            {"lastUpdateId": 100, "bids": [["100", "2"]], "asks": [["101", "3"]]},
            received_ts_ms=1,
        )

        async def flow():
            bridge = self._delta(200, 210, 100, "5", 10)
            await capture._begin_segment(100, bridge)
            self.assertEqual(capture._segment_id, "seg-test")
            opened = tape.opened[-1]
            self.assertEqual((opened["open_reason"], opened["start_update_id"],
                              opened["start_exchange_ts_ms"]), ("bootstrap", 100, 10))
            await capture._apply_and_publish(bridge, bridging=True)
            next_frame = self._delta(250, 260, 210, "6", 20)
            await capture._apply_and_publish(next_frame)
            self.assertEqual(len(tape.commits), 2)
            self.assertEqual(tape.commits[0][1]["book_update_id_before"], 100)
            self.assertEqual(tape.commits[0][1]["book_update_id_after"], 210)
            self.assertIsNotNone(tape.commits[0][1]["quote_event_payload"])
            self.assertEqual(tape.commits[1][1]["book_update_id_after"], 260)
            # Duplicate frame is persisted as raw evidence without a new quote.
            duplicate = self._delta(200, 210, 100, "5", 25)
            await capture._apply_and_publish(duplicate)
            self.assertEqual(len(tape.commits), 3)
            self.assertIsNone(tape.commits[2][1]["quote_event_payload"])
            self.assertEqual(tape.commits[2][1]["book_update_id_after"], 260)

            await capture._status("gap", error="depth sequence gap")
            self.assertEqual(tape.closed[-1][1]["close_reason"], "gap")
            self.assertIsNone(capture._segment_id)
            self.assertEqual(tape.transitions[-1]["to_state"], "gap")

            # A durable commit failure rotates the segment and raises so the
            # capture loop reconnects rather than claiming continuity.
            capture._segment_id = "seg-after-gap"
            tape.fail_commit = True
            with self.assertRaises(RuntimeError):
                await capture._apply_and_publish(self._delta(300, 310, 260, "7", 30))
            self.assertTrue(capture._persistence_failed)
            self.assertIsNone(capture._segment_id)

            capture._next_open_reason = "persistence_recovery"
            await capture._begin_segment(400, self._delta(400, 410, 399, "8", 40))
            self.assertEqual(tape.opened[-1]["open_reason"], "persistence_recovery")
            self.assertEqual(tape.opened[-1]["supersede_reason"], "unconfirmed_persistence")

        asyncio.run(flow())


class CaptureSeriesHistoryTests(unittest.TestCase):
    def test_new_series_use_named_bounded_queries(self):
        class Conn:
            def __init__(self):
                self.calls = []

            async def fetch(self, sql, *args):
                self.calls.append((sql, args))
                return [{"segment_id": "seg-1"}]

            async def fetchval(self, sql, *args):
                return 7

            async def close(self):
                pass

        conn = Conn()
        with patch("asyncpg.connect", AsyncMock(return_value=conn)):
            for series, table in (
                ("capture_segments", "microstructure_capture_segment"),
                ("capture_frames", "microstructure_capture_frame"),
                ("capture_transitions", "microstructure_capture_transition"),
            ):
                rows = asyncio.run(history.fetch(series, "solusdt", venue="futures",
                                                  limit=3, offset=2, url="postgresql://x/y"))
                self.assertEqual(len(rows), 1)
                sql, args = conn.calls[-1]
                self.assertIn(table, sql)
                self.assertEqual(args, ("SOLUSDT", "futures", 3, 2))
                count = asyncio.run(history.count(series, "SOLUSDT", url="postgresql://x/y"))
                self.assertEqual(count, 7)
            with self.assertRaises(ValueError):
                asyncio.run(history.fetch("capture_nope", "SOLUSDT", url="postgresql://x/y"))


class _FakeConn:
    """Scripted asyncpg connection recording every call."""

    def __init__(self, results):
        self.results = list(results)
        self.calls = []
        self.transaction_kwargs = None

    def _take(self, kind, sql, args):
        self.calls.append((kind, sql, args))
        expected, result, _ = self.results.pop(0)
        assert kind == expected, (kind, expected, sql)
        return result

    def transaction(self, **kwargs):
        self.transaction_kwargs = kwargs
        return _FakeTx()

    async def fetchval(self, sql, *args):
        return self._take("fetchval", sql, args)

    async def fetch(self, sql, *args):
        return self._take("fetch", sql, args)

    async def fetchrow(self, sql, *args):
        return self._take("fetchrow", sql, args)

    async def execute(self, sql, *args):
        return self._take("execute", sql, args)


class _FakeTx:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


class _FakeConnCtx:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *exc):
        return False

    def transaction(self, **kwargs):
        self.conn.transaction_kwargs = kwargs
        return _FakeTx()


class _FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return _FakeConnCtx(self._conn)


class WindowBoundedEvidenceReaderTests(unittest.TestCase):
    def test_reader_bounds_rows_and_reports_v2_contract(self):
        now = NOW
        committed_exchange = NOW - 1_000  # below end → proof_end = watermark
        segment = {
            "symbol": SCOPE.symbol, "venue": SCOPE.venue, "segment_id": "seg-1",
            "writer_session_id": "session-1", "segment_seq": 7,
            "open_reason": "restart", "close_reason": None, "state": "open",
            "opened_observer_ms": START - 1_000, "opened_at_ms": START - 1_000,
            "closed_observer_ms": None, "closed_at_ms": None,
            "start_update_id": 100, "start_exchange_ts_ms": START - 100,
            "start_received_ts_ms": START - 90,
            "last_raw_seq": 4_000, "last_quote_seq": 4_000,
            "committed_update_id": 900, "committed_exchange_ts_ms": committed_exchange,
            "committed_received_ts_ms": committed_exchange,
            "committed_observer_ms": committed_exchange,
            "committed_at_ms": committed_exchange, "config": {},
        }
        predecessor = {"quote_seq": 2_800, "frame_seq": 2_790, "update_id": 1,
                       "exchange_ts_ms": START - 50, "received_ts_ms": START - 40,
                       "source_quality": "exact_feed"}
        conn = _FakeConn([
            ("fetchval", now, None),          # db_now_ms
            ("fetch", [segment], None),       # segments
            ("fetch", [{"transition_seq": 900, "segment_id": "seg-1",
                        "writer_session_id": "session-1",
                        "observer_at_ms": START - 1_000,
                        "recorded_at_ms": START - 1_000,
                        "from_state": "connected", "to_state": "running",
                        "error_code": None}], None),       # transitions (per segment)
            ("fetchrow", predecessor, None),  # predecessor quote
            ("fetchrow", {"count": 1200, "min_seq": 2801, "max_seq": 4000,
                          "bad_window_quality": 0, "order_break": 0}, None),
            ("fetchrow", {"count": 1210, "min_seq": 2791, "max_seq": 4000,
                          "seq_break": 0, "book_chain_break": 0, "pu_mismatch": 0,
                          "bridge_boundary_bad": 0, "spot_missed": 0,
                          "invalid_range": 0, "advanced_after_mismatch": 0,
                          "max_receive_lag_ms": 5, "min_receive_lag_ms": 0}, None),
            ("fetchval", 0, None),            # missing_quote
            ("fetchval", 0, None),            # orphan_quote
        ])
        store = PostgresRuntimeStore("postgresql://fixture/fixture")
        store.pool = _FakePool(conn)
        evidence = asyncio.run(store.read_capture_continuity_evidence(
            SCOPE, start_ms=START, end_ms=NOW))
        self.assertEqual(evidence["evidence_version"], CONTINUITY_EVIDENCE_VERSION)
        self.assertEqual(evidence["window"], {"start_ms": START, "end_ms": NOW,
                                              "proof_end_ms": committed_exchange})
        self.assertFalse(evidence["transitions_capped"])
        self.assertEqual(evidence["segment_quote"]["predecessor"]["quote_seq"], 2_800)
        sqls = [(kind, sql, args) for kind, sql, args in conn.calls]
        transitions_sql = next(sql for kind, sql, _ in sqls
                               if kind == "fetch" and "capture_transition" in sql)
        self.assertIn("segment_id=$3", transitions_sql)
        quote_sql, quote_args = next((sql, args) for kind, sql, args in sqls
                                     if "quote_seq > $4" in sql)
        self.assertIn("quote_seq >= $4", quote_sql)
        self.assertIn("exchange_ts_ms <= $6", quote_sql)
        self.assertEqual(quote_args[3], 2_800)      # seeded at predecessor seq
        self.assertEqual(quote_args[4], 4_000)      # capped at last_quote_seq
        self.assertEqual(quote_args[5], NOW)        # window end bound
        frames_sql, frames_args = next((sql, args) for kind, sql, args in sqls
                                       if "frame_seq > $4" in sql)
        self.assertEqual(frames_args[3], 2_790)     # seeded at predecessor frame
        self.assertEqual(frames_args[4], 4_000)
        self.assertEqual(frames_args[5], NOW)
        # The v2 evidence must verify clean.
        result = verify_continuity(
            scope=SCOPE, start_ms=START, end_ms=NOW, read_at_ms=NOW,
            interval_ms=10_000, evidence=evidence,
        )
        self.assertEqual(result["status"], "proven", result["findings"])

    def test_reader_without_segments_returns_malformed_guarded_bundle(self):
        conn = _FakeConn([
            ("fetchval", NOW, None),
            ("fetch", [], None),
        ])
        store = PostgresRuntimeStore("postgresql://fixture/fixture")
        store.pool = _FakePool(conn)
        evidence = asyncio.run(store.read_capture_continuity_evidence(
            SCOPE, start_ms=START, end_ms=NOW))
        self.assertEqual(evidence["evidence_version"], CONTINUITY_EVIDENCE_VERSION)
        self.assertEqual(evidence["transitions"], [])
        result = verify_continuity(
            scope=SCOPE, start_ms=START, end_ms=NOW, read_at_ms=NOW,
            interval_ms=10_000, evidence=evidence,
        )
        self.assertEqual((result["status"], result["live_eligible"]), ("unknown", False))
        self.assertIn("capture_segment_missing", result["findings"])


class RetentionPruneTests(unittest.TestCase):
    def test_prune_deletes_older_than_floor_in_order(self):
        conn = _FakeConn([
            ("execute", "DELETE 12", None),
            ("execute", "DELETE 3", None),
            ("execute", "DELETE 0", None),
            ("execute", "DELETE 1", None),
        ])
        store = PostgresRuntimeStore("postgresql://fixture/fixture")
        store.pool = _FakePool(conn)
        now_ms = 10_000_000_000
        result = asyncio.run(store.prune_capture_retention(
            SCOPE, retention_ms=48 * 3_600_000, now_ms=now_ms))
        self.assertEqual(result, {"tape_rows": 12, "frame_rows": 3,
                                  "transition_rows": 0, "segment_rows": 1})
        floors = [args[-1] for _, _, args in conn.calls]
        self.assertEqual(floors, [now_ms - 48 * 3_600_000] * 4)
        order = [sql for _, sql, _ in conn.calls]
        self.assertIn("microstructure_event_tape", order[0])
        self.assertIn("microstructure_capture_frame", order[1])
        self.assertIn("microstructure_capture_transition", order[2])
        self.assertIn("state = 'closed'", order[3])

    def test_prune_rejects_nonpositive_retention(self):
        store = PostgresRuntimeStore("postgresql://fixture/fixture")
        store.pool = _FakePool(_FakeConn([]))
        with self.assertRaises(ValueError):
            asyncio.run(store.prune_capture_retention(SCOPE, retention_ms=0))

    def test_capture_prune_once_wiring(self):
        capture = BinanceSpotDepthCapture(MicrostructureSettings(
            redis_url="redis://unused", redis_prefix="test", symbol="SOLUSDT",
            venue="futures", tape_postgres=True, retention_hours=48,
        ))
        capture.store = FakeCaptureStore()
        capture.telemetry = None
        capture._telemetry_kernel = lambda: None
        tape = FakeContinuityTape()
        capture._durable_tape = AsyncMock(return_value=tape)
        pruned = asyncio.run(capture._prune_once())
        self.assertEqual(pruned["tape_rows"], 1)
        self.assertEqual(tape.prunes[-1]["retention_ms"], 48 * 3_600_000)

        import dataclasses
        capture.settings = dataclasses.replace(capture.settings, retention_hours=0)
        self.assertIsNone(asyncio.run(capture._prune_once()))
        self.assertEqual(len(tape.prunes), 1)

    def test_retention_hours_env_parse(self):
        with patch.dict("os.environ", {"MICROSTRUCTURE_RETENTION_HOURS": "24"}):
            self.assertEqual(MicrostructureSettings.from_env("SOLUSDT").retention_hours, 24)
        with patch.dict("os.environ", {"MICROSTRUCTURE_RETENTION_HOURS": "0"}):
            self.assertEqual(MicrostructureSettings.from_env("SOLUSDT").retention_hours, 0)
        with patch.dict("os.environ", {}, clear=False):
            import os
            os.environ.pop("MICROSTRUCTURE_RETENTION_HOURS", None)
            self.assertEqual(MicrostructureSettings.from_env("SOLUSDT").retention_hours, 48)


if __name__ == "__main__":
    unittest.main()
