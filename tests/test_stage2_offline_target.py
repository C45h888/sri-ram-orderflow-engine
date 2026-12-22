"""The standalone target CLI reads fixtures only, including legacy exports."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from decimal import ROUND_HALF_EVEN, ROUND_UP, Decimal, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from market_service.commands import target
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.microstructure.target_hypothesis import build_target_hypothesis
from market_service.microstructure.target_replay import score_target_history

ANCHOR = 2_000_000
EXPIRY = ANCHOR + 900_000
ROOT = Path(__file__).resolve().parents[1]


def _events(points, *, first_update_id=0, symbol="SOLUSDT", venue="futures"):
    half_spread = Decimal("0.5")
    states = [BestQuoteState(symbol, venue, i, ts, ts, Decimal(price) - half_spread,
                             Decimal(2), Decimal(price) + half_spread, Decimal(1))
              for i, (ts, price) in enumerate(points, start=first_update_id)]
    return [OrderBookEvent(a, b, Decimal(1)) for a, b in zip(states, states[1:])]


def _payloads(events):
    return [event.to_dict() for event in events]


def _hypothesis(**updates):
    return {
        "hypothesis_id": "target-export", "symbol": "SOLUSDT", "venue": "futures",
        "as_of_ms": ANCHOR, "expires_at_ms": EXPIRY, "horizon": "15m",
        "direction": "up", "reference_price": "100", "target_price": "101",
        "invalidation_price": "99", "prediction": "touch", "ofi": "1", **updates,
    }


def _invoke(args, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "stdin", io.StringIO(stdin)), redirect_stdout(out), redirect_stderr(err):
        try:
            status = target.main(args)
        except SystemExit as exc:
            status = exc.code
    return status, out.getvalue(), err.getvalue()


class OfflineTargetTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.later = _events([(ANCHOR + i * 10_000, 101 if i == 1 else 100) for i in range(91)],
                             first_update_id=7)
        self.later_file = self.write("later.json", {"events": _payloads(self.later)})

    def write(self, filename, document):
        path = self.directory / filename
        path.write_text(json.dumps(document), encoding="utf-8")
        return str(path)

    def ok(self, args, document=None):
        status, out, err = _invoke(args, json.dumps(document) if document is not None else "")
        self.assertEqual(status, 0, err)
        self.assertEqual(err, "")
        return json.loads(out)

    def error(self, args, message, *, stdin="", status=1):
        code, out, err = _invoke(args, stdin)
        self.assertEqual(code, status, err)
        self.assertEqual(out, "")
        self.assertIn(message, err)
        self.assertNotIn("Traceback", err)

    def test_build_then_score_frozen_hypothesis_with_first_predecessor(self):
        events = _events([(ANCHOR - (7 - i) * 10_000, 100) for i in range(8)])
        tape = {"tape": _payloads(events), "degraded_spans": [{
            "symbol": "ETHUSDT", "venue": "futures", "quality": "capture_gap",
            "start_ts_ms": ANCHOR - 40_000, "end_ts_ms": ANCHOR,
        }]}
        hypothesis = self.ok([
            "build", "-", "--target", "101", "--invalidation", "99", "--horizon", "15m",
            "--symbol", "solusdt", "--venue", "futures",
        ], tape)
        self.assertEqual(hypothesis, build_target_hypothesis(
            events, symbol="SOLUSDT", venue="futures", target_price="101",
            invalidation_price="99", horizon="15m",
        ))
        self.assertEqual(hypothesis["as_of_ms"], ANCHOR)
        self.assertEqual(hypothesis["anchor_update_id"], self.later[0].previous.update_id)
        self.assertEqual(hypothesis["prediction"], "abstain")
        self.assertEqual(hypothesis["reason"], "insufficient completed comparable paths")
        self.assertNotIn("published_at_ms", hypothesis)

        # Only the first transition's predecessor is at the anchor in this tape.
        report = self.ok(["score", "--hypotheses", "-", "--tape", self.later_file], hypothesis)
        row = report["scores"][0]
        self.assertEqual(row["hypothesis_id"], hypothesis["hypothesis_id"])
        self.assertEqual(row["outcome"], "reached")
        self.assertEqual(row["published_at_ms"], ANCHOR)
        self.assertEqual(row["publication_time_source"], "assumed_as_of")
        self.assertEqual(row["prediction"], "abstain")
        self.assertIsNone(row["correct"])
        self.assertEqual(row["comparison"], "abstained")

    def test_scores_legacy_export_forms_without_deriving_publication_time(self):
        hypothesis = _hypothesis()
        acquisition = {"acquisition": {"target_hypothesis": hypothesis}}
        forms = [hypothesis, [hypothesis], {"hypotheses": [hypothesis]},
                 {"target_hypothesis": hypothesis}, {"deterministic_state": acquisition},
                 {"run_record": {"deterministic_state": acquisition}},
                 {"source": "postgres", "record": {
                     "completed_at": "2026-01-01T00:00:00Z",
                     "run_record": {"deterministic_state": acquisition},
                 }}, {"record": {"run_record": {},
                                 "calculations": {"target_hypothesis": hypothesis}}}]
        expected = score_target_history([hypothesis], self.later)
        expected["scores"][0]["publication_time_source"] = "assumed_as_of"
        for document in forms:
            with self.subTest(document=document):
                hypothesis_file = self.write("hypotheses.json", document)
                report = self.ok([
                    "score", "--hypotheses", hypothesis_file, "--tape", self.later_file,
                ])
                self.assertEqual(report, expected)
        self.assertEqual(expected["groups"][0]["n_matched"], 1)

    def test_bundle_preserves_censoring_and_publication_outcomes(self):
        cases = [
            ("pending", "no_market_data_since_as_of", [], {}, None),
            ("pending", "tape_ends_before_expiry", [(0, 100), (10_000, 100)], {}, None),
            ("gap", "tape_discontinuity", [(0, 100), (20_000, 101)], {}, None),
            ("gap", "capture_gap", [(0, 100), (10_000, 101)], {}, [{
                "start_ts_ms": ANCHOR + 1, "end_ts_ms": ANCHOR + 5_000,
                "quality": "capture_gap",
            }]),
            ("ambiguous", "both_barriers_same_timestamp", [(0, 100), (10_000, 101), (10_000, 99)],
             {}, None),
            ("incomplete", "missing_start_quote", [(1, 100), (10_000, 101)], {}, None),
            ("incomplete", "reference_price_mismatch", [(0, 101), (10_000, 101)], {}, None),
            ("late", "barrier_at_or_before_publication", [(0, 100), (10_000, 101)],
             {"published_at_ms": ANCHOR + 10_000}, None),
            ("invalidated", None, [(0, 100), (10_000, 99)], {}, None),
            ("not_reached", None, [(i * 10_000, 100) for i in range(91)], {}, None),
        ]
        for outcome, reason, points, updates, spans in cases:
            with self.subTest(outcome=outcome, reason=reason):
                hypothesis = _hypothesis(**updates)
                events = _events([(ANCHOR + dt, price) for dt, price in points])
                bundle = {"hypotheses": {"target_hypothesis": hypothesis},
                          "tape": _payloads(events)}
                if spans is not None:
                    bundle["spans"] = spans
                result = self.ok(["score", "--input", "-"], bundle)
                expected = score_target_history([hypothesis], events, degraded_spans=spans)
                expected["scores"][0]["publication_time_source"] = (
                    "supplied" if updates else "assumed_as_of"
                )
                self.assertEqual(result, expected)
                row = result["scores"][0]
                self.assertEqual((row["outcome"], row["reason"]), (outcome, reason))
                if outcome in {"pending", "gap", "ambiguous", "incomplete", "late"}:
                    self.assertIsNone(row["actual"])

    def test_explicit_span_document_replaces_embedded_spans(self):
        span = {"start_ts_ms": ANCHOR + 1, "end_ts_ms": ANCHOR + 5_000,
                "quality": "capture_gap"}
        tape = {"tape": _payloads(self.later), "degraded_spans": [span]}
        path = self.write("embedded.json", tape)
        hypothesis_file = self.write("hypotheses.json", _hypothesis(published_at_ms=ANCHOR))
        args = ["score", "--hypotheses", hypothesis_file, "--tape", path]
        self.assertEqual(self.ok(args)["scores"][0]["outcome"], "gap")
        report = self.ok([*args, "--spans", "-"], {"degraded_spans": []})
        self.assertEqual(report["scores"][0]["outcome"], "reached")
        self.assertEqual(report["scores"][0]["publication_time_source"], "supplied")
        self.error([*args, "--spans", "-"], "spans JSON must be a list", stdin="null")

    def test_bad_scope_and_tape_objects_are_clear_errors(self):
        build = ["build", "-", "--target", "101", "--horizon", "15m"]
        events = _payloads(self.later[:2])
        for override in (["--symbol", "ETHUSDT"], ["--venue", "spot"]):
            self.error([*build, *override], "market scope mismatch", stdin=json.dumps(events))
        self.error(build, "tape must be in exchange order", stdin=json.dumps(events[::-1]))
        self.error(build, "no_intervals", stdin="[]")
        self.error(build, "tape[0].previous must be a JSON object",
                   stdin=json.dumps([{**events[0], "previous": []}]))
        self.error(build, "tape[0].current.exchange_ts_ms must be a non-negative integer",
                   stdin=json.dumps([{**events[0], "current": {**events[0]["current"],
                                                               "exchange_ts_ms": True}}]))
        self.error(build, "ends before it starts", stdin=json.dumps({"events": events,
                   "degraded_spans": [{"start_ts_ms": 2, "end_ts_ms": 1}]}))
        self.error(build, "duplicate JSON key", stdin='{"events": [], "events": []}')
        self.error(build, "NaN is not a JSON number", stdin="[NaN]")

    def test_scoring_and_build_pin_the_fixed_decimal_context(self):
        points = [(ANCHOR + i * 10_000, 101 if i == 1 else 100) for i in range(271)]
        tape = _events(points)
        hypotheses = [
            _hypothesis(hypothesis_id=f"h{k}", as_of_ms=ANCHOR + k * 900_000,
                        expires_at_ms=ANCHOR + (k + 1) * 900_000, prediction="no_touch",
                        ofi="-1", reference_price="100", target_price="101")
            for k in range(3)
        ]
        reports = []
        for rounding in (ROUND_HALF_EVEN, ROUND_UP):
            with localcontext() as ctx:
                ctx.prec = 7
                ctx.rounding = rounding
                reports.append(score_target_history(hypotheses, tape))
        self.assertEqual(reports[0], reports[1])
        self.assertEqual(reports[0]["groups"][0]["n_matched"], 3)
        self.assertEqual(reports[0]["groups"][0]["n_reached"], 1)

        build_points = [(ANCHOR - (7 - i) * 10_000, 100) for i in range(8)]
        build_events = _events(build_points)
        with localcontext() as ctx:
            ctx.prec = 7
            low_precision = build_target_hypothesis(
                build_events, symbol="SOLUSDT", venue="futures", target_price="101",
                invalidation_price="99", horizon="15m",
            )
        expected = build_target_hypothesis(
            build_events, symbol="SOLUSDT", venue="futures", target_price="101",
            invalidation_price="99", horizon="15m",
        )
        self.assertEqual(low_precision, expected)

    def test_backward_predecessor_transition_marks_the_replay_gapped(self):
        events = _events([(ANCHOR + i * 10_000, 100) for i in range(91)])
        hypothesis = _hypothesis(prediction="no_touch", ofi="-1")
        clean = score_target_history([hypothesis], events)["scores"][0]
        self.assertEqual((clean["outcome"], clean["reason"]), ("not_reached", None))
        victim = events[2]
        bad_prev = replace(victim.previous, update_id=0,
                           exchange_ts_ms=victim.previous.exchange_ts_ms - 50_000,
                           received_ts_ms=victim.previous.received_ts_ms - 50_000)
        corrupt = replace(victim, previous=bad_prev,
                          contribution=event_contribution(bad_prev, victim.current))
        gapped = score_target_history(
            [hypothesis], [*events[:2], corrupt, *events[3:]],
        )["scores"][0]
        self.assertEqual((gapped["outcome"], gapped["reason"]),
                         ("gap", "incompatible_transition_order"))

    def test_unlabeled_quality_is_not_exact_and_numeric_inputs_are_bounded(self):
        score = ["score", "--input", "-"]
        events = _payloads(self.later[:2])
        for hypothesis, message in [
            (_hypothesis(reference_price=" 100 "), "invalid decimal string for reference_price"),
            (_hypothesis(target_price="1e999999"), "invalid decimal string for target_price"),
            (_hypothesis(ofi="1e999999"), "invalid decimal string for ofi"),
        ]:
            with self.subTest(hypothesis=hypothesis):
                self.error(score, message, stdin=json.dumps({"hypotheses": hypothesis, "tape": events}))
        legacy = json.loads(json.dumps(events))
        legacy[0].pop("source_quality")
        report = self.ok(score, {"hypotheses": _hypothesis(), "tape": legacy})
        row = report["scores"][0]
        self.assertEqual((row["outcome"], row["reason"]), ("gap", "unclassified_legacy"))
        for bad_schema in (True, 99):
            corrupt = json.loads(json.dumps(events))
            corrupt[0]["schema_version"] = bad_schema
            self.error(score, "schema_version must be", stdin=json.dumps({
                "hypotheses": _hypothesis(), "tape": corrupt,
            }))

    def test_build_horizon_and_barrier_flags(self):
        path = self.write("anchor.json", _payloads(_events([(ANCHOR - 1, 100), (ANCHOR, 100)])))
        args = ["build", path, "--horizon", "4h", "--target"]
        hypothesis = self.ok([*args, "99"])
        self.assertEqual(hypothesis["direction"], "down")
        self.assertEqual(hypothesis["symbol"], "SOLUSDT")
        self.assertEqual(hypothesis["venue"], "futures")
        self.assertEqual(hypothesis["expires_at_ms"], ANCHOR + 4 * 60 * 60 * 1_000)
        self.assertIsNone(hypothesis["invalidation_price"])
        self.error([*args, "100"], "target_eq_current")
        self.error([*args, "99", "--invalidation", "98"], "opposite side")
        self.error([*args, "Infinity"], "expected a finite positive price")

    def test_bad_hypotheses_and_stdin_conflicts_are_clear_errors(self):
        score = ["score", "--input", "-"]
        events = _payloads(self.later[:2])
        for hypothesis, message in [
            ([], "must be a non-empty JSON list"), ([5], "hypotheses[0] must be a JSON object"),
            (_hypothesis(horizon=[]), "horizon must be one of"),
            (_hypothesis(published_at_ms=None), "published_at_ms must be a non-negative integer"),
            (_hypothesis(symbol="ETHUSDT"), "score tape market scope mismatch"),
        ]:
            with self.subTest(hypothesis=hypothesis):
                bundle = {"hypotheses": hypothesis, "tape": events}
                self.error(score, message, stdin=json.dumps(bundle))
        self.error(score, "separate hypotheses and tape fields", stdin='{"hypotheses": []}')
        self.error(score, "cannot read score input JSON from stdin", stdin="{")
        self.error([*score, "--tape", self.later_file], "--input cannot be combined", status=2)
        self.error(["score", "--hypotheses", "-", "--tape", "-"], "only one file", status=2)

    def test_module_runs_without_runtime_adapters_providers_or_network(self):
        code = """
import runpy
import sys

class OfflineImports:
    @staticmethod
    def find_spec(name, *args):
        forbidden = ("nooa", "nooa_cli", "market_service.nooa_harness", "market_service.config",
                     "market_service.clients", "market_service.runtime.postgres_store",
                     "market_service.runtime.redis_store", "redis", "asyncpg", "openai", "socket")
        if any(name == prefix or name.startswith(prefix + ".") for prefix in forbidden):
            raise AssertionError(f"offline target imported {name}")

sys.meta_path.insert(0, OfflineImports())
sys.argv[0] = "market_service.commands.target"
runpy.run_module(sys.argv[0], run_name="__main__")
"""
        result = subprocess.run(
            [sys.executable, "-S", "-c", code, "score", "--input", "-"], cwd=ROOT,
            input=json.dumps({"hypotheses": _hypothesis(), "tape": _payloads(self.later[:1])}),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["scores"][0]["outcome"], "reached")


if __name__ == "__main__":
    unittest.main()
