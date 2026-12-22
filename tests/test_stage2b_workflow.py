"""End-to-end checks of the offline Stage 2B seams (no live services)."""

from __future__ import annotations

import json
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_UP, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

from market_service.market_calculation import (
    Exclusion, FrameError, FrozenInputs, InvalidRequest, TapeRow, TapeSlice, evaluate,
    fit_evidence_row_from_ledger, frame_from_document, frame_to_bytes, frame_to_document,
    freeze_frame, inputs_from_bytes, inputs_to_bytes, inputs_to_document, operation_names,
    parse_request, prove_fit_by_replay,
)
from market_service.market_calculation import registry
from market_service.market_calculation.fit_history import FitHistory, FitHistoryError
from market_service.microstructure.contracts import OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.postgres_store import PostgresRuntimeStore

from .test_stage2b_ofi_exceedance import BASE, SCOPE, _events, _frame, _quote, _slice, _tick


ANSWERS = {
    "ofi_exceedance": {"target_price": "101.005", "horizon": "15m"},
    "ofi_intervals": {},
    "average_depth": {},
    "observations": {},
    "fit_evidence": {"evidence_id": "fixture-fit"},
    "price_impact_fit": {},
    "depth_scaling_fit": {},
    "impact_diagnostic": {},
    "forward_features": {},
    "forward_pairs": {"horizon": "5s"},
    "forward_fit": {"horizon": "5s"},
    "forward_distribution": {"horizon": "15m"},
    "forward_forecast": {"horizon": "60s"},
    "terminal_threshold": {"horizon": "5s", "thresholds": [{"price": "100.00", "comparison": "gte"}]},
    "midpoint_target": {"target_price": "101", "horizon": "15m"},
    "absorption_events": {},
    "wall_events": {},
    "flow_response_comparison": {"horizon": "5s"},
    "hypothesis_test": {"horizon": "5s", "hypothesis": "positive_mean_at_mean_x",
                        "hypothesis_id": "h-1", "family_id": "fixture-family"},
    "skill_decay": {},
    "discipline_audit": {},
}


def _body(operation: str, **values) -> bytes:
    return json.dumps({
        "schema_version": 1, "operation": operation, **SCOPE.to_state(),
        **ANSWERS[operation], **values,
    }).encode("ascii")


def _freeze(events: list[OrderBookEvent], **options):
    start = events[0].previous.exchange_ts_ms if events else BASE - 1
    read = events[-1].current.received_ts_ms + 100 if events else BASE + 500
    source = _slice(events, read_at_ms=read)
    return freeze_frame(scope=SCOPE, read_at_ms=read, start_ms=start, tick=_tick(),
                        **{"offline_fixture": True, "slices": (source,), **options})


def _directional_frame():
    quotes = [replace(_quote(i, Decimal("100") + Decimal(i) / 100), bid_qty=Decimal(2))
              for i in range(368)]
    return _freeze([OrderBookEvent(a, b, event_contribution(a, b)) for a, b in zip(quotes, quotes[1:])])


def _cli(module: str, *arguments: str, input: bytes | None = None):
    return subprocess.run([sys.executable, "-B", "-m", f"market_service.commands.{module}",
                           *arguments], input=input, capture_output=True, check=False, timeout=10)


class RegistryWorkflowTests(unittest.TestCase):
    def test_all_operations_have_variants_and_fail_closed_before_math(self):
        self.assertEqual(tuple(ANSWERS), operation_names())
        empty = _freeze([])
        retained = _frame(offline_fixture=False)
        events = _events()
        stamp = events[-1].current.exchange_ts_ms
        excluded = _freeze(events, exclusions=(Exclusion(stamp, stamp + 1, "open_gap"),))
        for operation in operation_names():
            with self.subTest(operation=operation):
                request = parse_request(_body(operation))
                self.assertEqual(request, parse_request(json.dumps(request.to_dict()).encode()))
                with self.assertRaisesRegex(InvalidRequest, "unknown_field"):
                    parse_request(_body(operation, injected_parameter=1))
                for frame, status, code in (
                    (empty, "insufficient", "empty_event_tape"),
                    (retained, "refused", "live_continuity_unproved"),
                    (excluded, "refused", "anchor_excluded"),
                ):
                    answer = evaluate(request, frame).to_dict()
                    self.assertEqual(answer["operation"], operation)
                    self.assertEqual(answer["request"], request.to_dict())
                    self.assertEqual(answer["status"], status)
                    self.assertEqual(answer["reason"]["code"], code)
                    self.assertIsNone(answer["result"])
                    self.assertEqual(answer["snapshot"]["id"], frame.snapshot_id)

    def test_unexpected_failures_and_budgets_are_typed_and_sanitized(self):
        def boom(*_):
            raise RuntimeError("secret-that-must-not-return")

        frame = _frame()
        for name, spec in registry.OPERATIONS.items():
            with self.subTest(operation=name), patch.object(registry, "OPERATIONS", {
                **registry.OPERATIONS, name: replace(spec, run=boom),
            }):
                output = evaluate(parse_request(_body(name)), frame).to_dict()
                self.assertEqual(output["status"], "error")
                self.assertEqual(output["reason"]["code"], "calculation_failed")
                self.assertIsNone(output["result"])
                self.assertNotIn("secret-that-must-not-return", json.dumps(output))
        name = "ofi_exceedance"
        spec = registry.OPERATIONS[name]
        for run, code in (
            (lambda *_: {"excess": "x" * 16_384}, "result_budget_exceeded"),
            (lambda *_: {"not_a_measurement": float("nan")}, "result_encoding_failed"),
            (lambda *_: {"wrong_result_shape": True}, "result_contract_mismatch"),
        ):
            with patch.object(registry, "OPERATIONS", {name: replace(spec, run=run)}):
                output = evaluate(parse_request(_body(name)), frame)
                self.assertEqual((output.status, output.reason.code), ("error", code))
                self.assertLess(len(output.to_bytes()), 16_384)

    def test_canonical_saved_inputs_and_fixed_decimal_context(self):
        events = _events()
        normal = _freeze(events)
        reversed_sources = _freeze(events, slices=(_slice(events[::-1], read_at_ms=normal.read_at_ms),))
        self.assertEqual(frame_to_bytes(normal), frame_to_bytes(reversed_sources))
        history = FitHistory(SCOPE, normal.read_at_ms, "ledger-fixture:0", ())
        inputs = FrozenInputs(normal, history)
        self.assertNotEqual(inputs.snapshot_id, normal.snapshot_id)
        restored = inputs_from_bytes(inputs_to_bytes(inputs))
        request = parse_request(_body("ofi_exceedance"))
        result = evaluate(request, inputs)
        self.assertEqual(result.sources[-1]["history_id"], history.history_id)
        self.assertEqual(result.snapshot["id"], inputs.snapshot_id)
        with localcontext() as ctx:
            ctx.prec = 7
            ctx.rounding = ROUND_UP
            self.assertEqual(result.to_bytes(), evaluate(request, restored).to_bytes())
        document = inputs_to_document(inputs)
        document["snapshot_id"] = normal.snapshot_id
        with self.assertRaisesRegex(FrameError, "snapshot_id_mismatch"):
            inputs_from_bytes(json.dumps(document).encode())

    def test_frame_reload_wont_coerce_clocks_or_ignore_fields(self):
        frame = _frame()
        document = frame_to_document(frame)
        quote = document["sources"][0]["rows"][0]["event"]["current"]
        quote["update_id"] = True
        with self.assertRaises(FrameError):
            frame_from_document(document)
        document = frame_to_document(frame)
        document["trust_me"] = True
        with self.assertRaises(FrameError):
            frame_from_document(document)
        first = frame.slices[0].rows[0]
        early = TapeRow(first.event, first.event.current.received_ts_ms - 1)
        with self.assertRaisesRegex(FrameError, "incompatible_source_clocks"):
            _freeze(_events(), slices=(replace(frame.slices[0], rows=(early,),
                                              cutoff_ms=early.available_at_ms),))

    def test_prior_proof_replays_the_entire_fit_not_just_a_beta_claim(self):
        frame = _frame()
        computed = evaluate(parse_request(_body("price_impact_fit")), frame)
        self.assertEqual(computed.status, "ok")
        result = computed.to_dict()["result"]
        fit = result["fit"]
        row = fit_evidence_row_from_ledger({
            **fit, "evidence_id": "fixture-fit", "inserted_at_ms": frame.read_at_ms + 1,
            "generated_at_ms": frame.read_at_ms, "depth_estimator": result["depth_estimator"],
            "price_impact_fit": fit,
        })
        proof = prove_fit_by_replay(row, frame)
        history = FitHistory(SCOPE, row.inserted_at_ms, "fixture-ledger:1", (row,), proofs=(proof,))
        self.assertEqual(history.quality_proof(row), proof)
        changed = replace(row, price_impact_fit=replace(row.price_impact_fit, beta=Decimal("0.49")))
        self.assertIsNone(history.quality_proof(changed))
        with self.assertRaisesRegex(FitHistoryError, "prior_replay_fit_mismatch"):
            prove_fit_by_replay(changed, frame)
        with self.assertRaisesRegex(FitHistoryError, "prior_replay_incompatible"):
            prove_fit_by_replay(row, _frame(offline_fixture=False))

    def test_same_best_quotes_do_not_prove_a_reordered_transition(self):
        events = _events()
        event = events[-1]
        previous = replace(event.previous, update_id=event.previous.update_id - 1,
                           exchange_ts_ms=event.previous.exchange_ts_ms - 1,
                           received_ts_ms=event.previous.received_ts_ms - 1)
        events[-1] = replace(event, previous=previous)
        frame = _freeze(events)
        self.assertIn("incompatible_transition_order", {span.reason for span in frame.exclusions})
        result = evaluate(parse_request(_body("forward_features")), frame)
        self.assertEqual((result.status, result.reason.code), ("refused", "anchor_excluded"))

    def test_exclusion_reason_detail_is_bounded_without_losing_total(self):
        events = _events()
        stamp = events[0].previous.exchange_ts_ms
        spans = tuple(Exclusion(stamp, stamp + 1, f"fixture:{i:03}:{'x' * 140}")
                      for i in range(512))
        output = evaluate(parse_request(_body("ofi_intervals")), _freeze(events, exclusions=spans))
        self.assertEqual(output.status, "ok")
        self.assertLessEqual(len(output.to_bytes()), 16_384)
        self.assertEqual(output.coverage["exclusions"], 512)
        detail = output.coverage["exclusions_by_reason"]
        self.assertEqual(detail["total_reasons"], 512)
        self.assertEqual(detail["remaining_exclusions"], 504)
        self.assertEqual(list(detail["counts"]), [span.reason for span in spans[:8]])

    def test_offline_command_validates_then_evaluates_without_a_store(self):
        frame = _frame()
        request = _body("ofi_exceedance")
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "saved.json"
            path.write_bytes(frame_to_bytes(frame))
            executed = _cli("calculate", "--request", "-", "--frame", str(path), input=request)
            self.assertEqual(executed.returncode, 0, executed.stderr)
            self.assertEqual(executed.stdout, evaluate(parse_request(request), frame).to_bytes() + b"\n")
            missing = str(Path(temporary) / "missing.json")
            rejected = _cli("calculate", "--request", "-", "--frame", missing, input=b"{}")
            self.assertEqual(rejected.returncode, 2)
            self.assertEqual(json.loads(rejected.stdout)["error"]["code"], "unsupported_schema_version")
            unreadable = _cli("calculate", "--request", "-", "--frame", missing, input=request)
            self.assertEqual(unreadable.returncode, 1)
            self.assertEqual(json.loads(unreadable.stdout)["reason"]["code"], "source_unavailable")
            document = frame_to_document(frame)
            document["offline_fixture"] = False  # Identity no longer matches.
            path.write_text(json.dumps(document), encoding="ascii")
            rejected_frame = _cli("calculate", "--request", "-", "--frame", str(path), input=request)
            failure = json.loads(rejected_frame.stdout)
            self.assertEqual(rejected_frame.returncode, 1)
            self.assertEqual((failure["status"], failure["reason"]["code"]),
                             ("error", "snapshot_id_mismatch"))
            path.write_bytes(b"")
            empty = _cli("calculate", "--request", "-", "--frame", str(path), input=request)
            self.assertEqual(empty.returncode, 1)
            self.assertEqual(json.loads(empty.stdout)["reason"]["code"], "invalid_inputs_document")


class MidpointWorkflowTests(unittest.TestCase):
    def test_thin_long_horizon_abstains_and_bad_barriers_refuse(self):
        frame = _frame()
        thin = evaluate(parse_request(_body("midpoint_target", horizon="4h")), frame)
        self.assertEqual(thin.status, "ok")
        self.assertEqual(thin.result["prediction"], "abstain")
        self.assertEqual(thin.request["lookback_minutes"], 1080)
        self.assertEqual(thin.result["expires_at_ms"] - thin.result["as_of_ms"], 14_400_000)
        self.assertIsNone(thin.result["probability"])
        invalid = evaluate(parse_request(_body("midpoint_target", invalidation_price="100.50")), frame)
        self.assertEqual((invalid.status, invalid.reason.code), ("refused", "invalid_barrier_side"))

    def test_calculate_then_score_later_tape_against_the_bound_quote(self):
        frame = _directional_frame()
        request = parse_request(_body("midpoint_target", target_price="103.70", invalidation_price="103"))
        prediction = evaluate(request, frame)
        self.assertEqual(prediction.status, "ok")
        self.assertEqual(prediction.result["prediction"], "touch")
        self.assertEqual(prediction.result["completed_comparable_paths"], 4)
        self.assertNotIn("published_at_ms", prediction.result)
        first = frame.anchor.current
        next_quote = replace(first, update_id=first.update_id + 1,
                             exchange_ts_ms=first.exchange_ts_ms + 10_000,
                             received_ts_ms=first.received_ts_ms + 10_000,
                             bid_price=Decimal("103.70"), ask_price=Decimal("103.71"))
        with TemporaryDirectory() as temporary:
            result_path = Path(temporary) / "hypothesis.json"
            result_path.write_bytes(prediction.to_bytes())
            answers = ((first, "reached", None),
                       (replace(first, update_id=first.update_id - 1), "incomplete", "reference_quote_mismatch"))
            for anchor, outcome, reason in answers:
                future = [OrderBookEvent(anchor, next_quote, event_contribution(anchor, next_quote))]
                scored = _cli("target", "score", "--hypotheses", str(result_path), "--tape", "-",
                              input=json.dumps([event.to_dict() for event in future]).encode())
                self.assertEqual(scored.returncode, 0, scored.stderr)
                row = json.loads(scored.stdout)["scores"][0]
                self.assertEqual((row["outcome"], row["reason"]), (outcome, reason))
                self.assertEqual(row["publication_time_source"], "assumed_as_of")
                self.assertEqual(row["hypothesis_id"], prediction.result["hypothesis_id"])

    def test_score_rejects_noncanonical_bound_quote_shapes(self):
        frame = _directional_frame()
        prediction = evaluate(parse_request(_body(
            "midpoint_target", target_price="103.70", invalidation_price="103",
        )), frame)
        self.assertEqual(prediction.status, "ok")
        first = frame.anchor.current
        next_quote = replace(first, update_id=first.update_id + 1,
                             exchange_ts_ms=first.exchange_ts_ms + 10_000,
                             received_ts_ms=first.received_ts_ms + 10_000,
                             bid_price=Decimal("103.70"), ask_price=Decimal("103.71"))
        future = [OrderBookEvent(first, next_quote, event_contribution(first, next_quote))]
        document = json.loads(prediction.to_bytes())

        def mutate(change):
            row = json.loads(json.dumps(document))
            change(row["result"]["reference_quote"])
            return row

        cases = (
            lambda quote: quote.update(update_id=str(quote["update_id"])),
            lambda quote: quote.update(update_id=quote["update_id"] + 0.9),
            lambda quote: quote.update(update_id=f"{quote['update_id'] // 100}_{quote['update_id'] % 100}"),
            lambda quote: quote.update(exchange_ts_ms=quote["exchange_ts_ms"] + 0.5),
            lambda quote: quote.update(received_ts_ms=f" {quote['received_ts_ms']} "),
            lambda quote: quote.update(l2={"unexpected": True}),
            lambda quote: quote.update(schema_version=str(quote["schema_version"])),
            lambda quote: quote.pop("schema_version"),
            lambda quote: quote.update(schema_version=99),
            lambda quote: quote.update(bid_qty=int(Decimal(quote["bid_qty"]))),
            lambda quote: quote.update(bid_qty=f"+{quote['bid_qty']}"),
            lambda quote: quote.update(ask_qty="Infinity"),
            lambda quote: quote.update(bid_price="NaN"),
        )
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "hypothesis.json"
            for index, change in enumerate(cases):
                with self.subTest(case=index):
                    path.write_text(json.dumps(mutate(change)), encoding="ascii")
                    scored = _cli("target", "score", "--hypotheses", str(path), "--tape", "-",
                                  input=json.dumps([event.to_dict() for event in future]).encode())
                    self.assertEqual(scored.returncode, 1, scored.stdout)
                    self.assertEqual(scored.stdout, b"")
                    self.assertIn(b"invalid bound reference quote", scored.stderr)


class FitSourceQueryTests(unittest.IsolatedAsyncioTestCase):
    async def test_source_queries_bind_scope_cutoff_before_touching_a_pool(self):
        store = PostgresRuntimeStore("no-network-test-placeholder")
        store.pool = AsyncMock()
        store.pool.fetch.return_value = [{"evidence_id": "first"}, {"evidence_id": "overflow"}]
        rows, capped = await store.read_prior_microstructure_fits(
            SCOPE, available_by_ms=BASE, strictly_before_ms=BASE - 1000,
            interval_seconds=10, limit=1,
        )
        self.assertEqual(rows, [{"evidence_id": "first"}])
        self.assertTrue(capped)
        sql, *arguments = store.pool.fetch.await_args.args
        when = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=BASE)
        self.assertEqual(arguments, [SCOPE.symbol, SCOPE.venue, when, BASE - 1000, 10, 2])
        self.assertIn("inserted_at <= $3", sql)
        self.assertIn("window_end_ms < $4", sql)
        self.assertIn("CEIL(EXTRACT(EPOCH FROM inserted_at)", sql)
        self.assertIn('evidence_id COLLATE "C"', sql)
        with self.assertRaises(ValueError):
            await store.read_prior_microstructure_fits(
                SCOPE, available_by_ms=BASE, strictly_before_ms=BASE, interval_seconds=True,
            )
        store.pool.fetch.assert_awaited_once()
        store.pool.fetchrow.return_value = None
        row = await store.read_microstructure_fit_as_of(SCOPE, "only-this-id", available_by_ms=BASE)
        self.assertIsNone(row)
        sql, *arguments = store.pool.fetchrow.await_args.args
        self.assertIn("evidence_id = $3 AND inserted_at <= $4", sql)
        self.assertEqual(arguments, [SCOPE.symbol, SCOPE.venue, "only-this-id", when])
