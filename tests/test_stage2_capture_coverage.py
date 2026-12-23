"""Bounded, reader-only continuity diagnostics never certify legacy tape."""

import asyncio
import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import AsyncMock, patch

from market_service.commands import capture_coverage as cli
from market_service.runtime.capture_scope import capture_scope, configured_capture_scope


SCOPE = capture_scope("solusdt", "perp")
NOW = 10_000_000
START = NOW - 30 * 60_000


def _status(state, stamp, **updates):
    return json.dumps({**SCOPE.to_state(), "state": state, "updated_at_ms": stamp, **updates})


def _transition(state, previous, stamp):
    return f"{stamp}-0", {"payload": _status(state, stamp, from_state=previous, to_state=state)}


def _clean_evidence():
    return {
        "evidence_version": "capture-continuity-evidence-v2",
        "db_now_ms": NOW,
        "window": {"start_ms": START, "end_ms": NOW, "proof_end_ms": NOW},
        "segments": [{
            "symbol": SCOPE.symbol, "venue": SCOPE.venue, "segment_id": "seg-1",
            "writer_session_id": "session-1", "segment_seq": 1,
            "open_reason": "bootstrap", "close_reason": None, "state": "open",
            "opened_observer_ms": START - 1_000, "opened_at_ms": START - 1_000,
            "closed_observer_ms": None, "closed_at_ms": None,
            "start_update_id": 100, "start_exchange_ts_ms": START - 100,
            "start_received_ts_ms": START - 90,
            "last_raw_seq": 5, "last_quote_seq": 2,
            "committed_update_id": 210, "committed_exchange_ts_ms": NOW,
            "committed_received_ts_ms": NOW, "committed_observer_ms": NOW,
            "committed_at_ms": NOW, "config": {"policy_version": "capture-continuity-v2"},
        }],
        "transitions": [{
            "transition_seq": 1, "segment_id": "seg-1", "writer_session_id": "session-1",
            "observer_at_ms": START - 1_000, "recorded_at_ms": START - 1_000,
            "from_state": None, "to_state": "running", "error_code": None,
        }],
        "transitions_capped": False,
        "segment_quote": {
            # Window-scoped: the predecessor quote (seq 1) seeds the read;
            # in-window rows start at seq 2.
            "stats": {"count": 1, "min_seq": 2, "max_seq": 2,
                      "bad_window_quality": 0, "order_break": 0},
            "predecessor": {"quote_seq": 1, "frame_seq": 1, "update_id": 105,
                            "exchange_ts_ms": START - 50, "received_ts_ms": START - 40,
                            "source_quality": "exact_feed"},
        },
        "segment_frames": {
            "count": 4, "min_seq": 2, "max_seq": 5, "seq_break": 0,
            "book_chain_break": 0, "pu_mismatch": 0, "bridge_boundary_bad": 0,
            "spot_missed": 0, "invalid_range": 0, "advanced_after_mismatch": 0,
            "max_receive_lag_ms": 10, "min_receive_lag_ms": 0,
        },
        "link": {"missing_quote": 0, "orphan_quote": 0},
    }


class CoverageTests(unittest.TestCase):
    def test_capture_alias_and_rest_override_are_independent(self):
        with patch.dict("os.environ", {"MICROSTRUCTURE_VENUE": "usdm", "MICROSTRUCTURE_SYMBOL": "ETHUSDT",
                                      "POLL_SYMBOLS": "BTCUSDT", "SYMBOLS": "BNBUSDT",
                                      "OPERATOR_CAPTURE_SYMBOL": "DOGEUSDT"}, clear=True):
            self.assertEqual(configured_capture_scope().to_state(), {"symbol": "ETHUSDT", "venue": "futures"})
            self.assertEqual(configured_capture_scope(operator_env=True).symbol, "DOGEUSDT")

    def test_stale_status_and_degraded_observations(self):
        sample = cli._summarize_capture(SCOPE, _status("running", NOW - 20_000), [
            _transition("running", "reconnecting", START + 300),
            _transition("gap", "running", START + 100),
            _transition("running", "bootstrapping", START - 1),
        ], start_ms=START, read_at_ms=NOW)
        self.assertEqual(sample["transitions"]["predecessor"]["state"], "running")
        self.assertEqual(sample["transitions"]["in_window"], 2)
        self.assertEqual(sample["status"]["age_ms"], 20_000)
        self.assertEqual(sample["findings"], ["capture_status_stale", "non_running_transition_observed",
                                               "retained_transition_chain_inconsistent"])

    def test_missing_predecessor_and_rows_at_cutoff(self):
        with patch.object(cli, "TRANSITION_LIMIT", 2):
            sample = cli._summarize_capture(SCOPE, _status("running", NOW + 10), [
                _transition("running", "reconnecting", NOW),
                ("100-0", {"payload": "malformed"}),
                _transition("running", "bootstrapping", START - 1),
            ], start_ms=START, read_at_ms=NOW)
        self.assertEqual(sample["findings"], ["capture_status_after_read_cutoff",
            "transition_invalid_or_outside_cutoff", "transition_read_capped", "transition_predecessor_missing"])
        self.assertIsNone(sample["transitions"]["predecessor"])

    def test_durable_sample_distinguishes_holes_and_clock_skew_from_proof(self):
        rows = [{"exchange_ts_ms": NOW - gap, "received_ts_ms": NOW - gap + lag, "quality": quality}
                for gap, lag, quality in [(100, -25, "exact_feed"), (20_100, 100, "bootstrap"),
                                          (22_000, 10, "exact_feed")]]
        with patch.object(cli, "DURABLE_SAMPLE_LIMIT", 2):
            sample = cli._summarize_durable(rows, start_ms=START, read_at_ms=NOW)
        self.assertEqual((sample["sampled"], sample["observation_holes"], sample["max_inter_observation_ms"]),
                         (2, 1, 20_000))
        self.assertEqual(sample["min_receive_minus_exchange_ms"], -25)
        self.assertEqual(sample["findings"], ["durable_sample_capped",
            "durable_non_exact_or_unlabelled_events_observed", "durable_observation_holes",
            "durable_exchange_ahead_of_receive_clock"])

    def test_clean_observations_do_not_admit_live_scenarios(self):
        redis = cli._summarize_capture(SCOPE, _status("running", NOW - 1), [
            _transition("running", "bootstrapping", START - 1),
        ], start_ms=START, read_at_ms=NOW)
        durable = {"oldest_exchange_ms": START - 100, "newest_exchange_ms": NOW - 100,
                   "window_sample": {"findings": []}}
        evidence = _clean_evidence()
        with patch.object(cli, "_capture_sample", AsyncMock(return_value=redis)), \
                patch.object(cli, "_durable_sample", AsyncMock(return_value=durable)), \
                patch.object(cli, "_continuity_evidence", AsyncMock(return_value=evidence)):
            result = asyncio.run(cli.inspect_coverage(SCOPE, 30, read_at_ms=NOW))
        self.assertEqual(result["status"], "proven")
        self.assertTrue(result["live_eligible"])
        self.assertEqual(result["proven_continuous_from_ms"], START)
        self.assertEqual(result["proven_through_ms"], NOW)
        self.assertEqual(result["eligible_closed_windows"], 180)
        self.assertEqual(result["eligible_closed_buckets"]["10"], 180)
        self.assertEqual(result["eligible_closed_buckets"]["15"], 119)
        self.assertEqual(result["eligible_closed_buckets"]["30"], 59)

    def test_missing_or_legacy_proof_stays_unknown(self):
        redis = cli._summarize_capture(SCOPE, _status("running", NOW - 1), [], start_ms=START,
                                       read_at_ms=NOW)
        durable = {"oldest_exchange_ms": START - 100, "newest_exchange_ms": NOW - 100,
                   "window_sample": {"findings": []}}
        with patch.object(cli, "_capture_sample", AsyncMock(return_value=redis)), \
                patch.object(cli, "_durable_sample", AsyncMock(return_value=durable)), \
                patch.object(cli, "_continuity_evidence", AsyncMock(return_value={
                    "db_now_ms": NOW, "segments": [], "transitions": [],
                    "transitions_capped": False,
                })):
            result = asyncio.run(cli.inspect_coverage(SCOPE, 30, read_at_ms=NOW))
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["live_eligible"])
        self.assertIsNone(result["proven_continuous_from_ms"])
        self.assertIsNone(result["eligible_closed_windows"])
        self.assertIn("capture_segment_missing", result["findings"])

    def test_source_failure_does_not_use_writer_or_report_success(self):
        with patch.dict("os.environ", {"REDIS_URL": "redis://wrong", "DATABASE_URL": "postgresql://wrong"},
                        clear=True), patch.object(cli, "RedisRuntimeStore") as redis, \
                patch.object(cli.asyncpg, "connect", AsyncMock()) as connect, redirect_stdout(io.StringIO()) as out:
            status = cli.main(["--lookback-minutes", "30"])
        self.assertEqual(status, 1)
        result = json.loads(out.getvalue())
        self.assertEqual(result["status"], "error")
        self.assertFalse(result["live_eligible"])
        redis.assert_not_called()
        connect.assert_not_awaited()

    def test_gap_or_recovery_boundary_degrades_proof(self):
        redis = cli._summarize_capture(SCOPE, _status("running", NOW - 1), [], start_ms=START,
                                       read_at_ms=NOW)
        durable = {"oldest_exchange_ms": START - 100, "newest_exchange_ms": NOW - 100,
                   "window_sample": {"findings": []}}
        evidence = _clean_evidence()
        evidence["segments"][0]["open_reason"] = "reconnect"
        evidence["segments"][0]["start_exchange_ts_ms"] = START + 1
        with patch.object(cli, "_capture_sample", AsyncMock(return_value=redis)), \
                patch.object(cli, "_durable_sample", AsyncMock(return_value=durable)), \
                patch.object(cli, "_continuity_evidence", AsyncMock(return_value=evidence)):
            result = asyncio.run(cli.inspect_coverage(SCOPE, 30, read_at_ms=NOW))
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["live_eligible"])
        self.assertIn("window_starts_before_segment", result["findings"])

    def test_off_capture_scope_refuses_before_store_reads(self):
        with patch.dict("os.environ", {"OPERATOR_CAPTURE_SYMBOL": "ETHUSDT", "OPERATOR_CAPTURE_VENUE": "spot"},
                        clear=True), patch.object(cli, "inspect_coverage", AsyncMock()) as inspect, \
                redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cli.main(["--symbol", "SOLUSDT", "--venue", "spot"]), 2)
        self.assertEqual(json.loads(out.getvalue())["reason"], "scope_not_captured")
        inspect.assert_not_awaited()

    def test_proven_returns_zero_and_unknown_returns_two(self):
        for status, expected in (("proven", 0), ("unknown", 2), ("degraded", 2)):
            with self.subTest(status=status), \
                    patch.object(cli, "inspect_coverage", AsyncMock(return_value={
                        "status": status, "live_eligible": status == "proven",
                    })), redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["--lookback-minutes", "30"]), expected)

    def test_explicit_empty_scope_is_not_defaulted(self):
        with patch.dict("os.environ", {}, clear=True), patch.object(cli, "inspect_coverage", AsyncMock()) as inspect, \
                redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as exit_error:
                cli.main(["--venue", ""])
        self.assertEqual(exit_error.exception.code, 2)
        inspect.assert_not_awaited()
