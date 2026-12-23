"""Stage 2C continuity proof, capture persistence wiring and probe series."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from market_service.microstructure.capture import (
    BinanceSpotDepthCapture, MicrostructureSettings,
)
from market_service.microstructure.continuity import (
    CONTINUITY_POLICY_VERSION, DEFAULT_POLICY, required_ofi_buckets, verify_continuity,
)
from market_service.microstructure.contracts import DepthDelta
from market_service.microstructure.orderbook import OrderBookReconstructor
from market_service.runtime import history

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


if __name__ == "__main__":
    unittest.main()
