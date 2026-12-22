"""Offline Stage 2B slice: typed request, frozen frame, and OFI exceedance."""

from __future__ import annotations

import ast
import json
import unittest
from decimal import Decimal
from pathlib import Path

from market_service.market_calculation import (
    CalculationEnvelope, Exclusion, InvalidRequest, ResultTooLarge, TapeRow, TapeSlice,
    TickEvidence, evaluate, frame_from_bytes, frame_from_document, frame_to_bytes,
    frame_to_document, freeze_frame, operation_names, parse_request,
    registered_tick_evidence, registry_is_complete, request_operation_names, validation_error,
)
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scope import Scope


SCOPE = Scope("SOLUSDT", "futures")
BASE = 1_700_000_000_000
TICK = Decimal("0.01")
TARGET = Decimal("101.005")


def _quote(index: int, bid: Decimal) -> BestQuoteState:
    exchange = BASE - 1 if index == 0 else BASE + (index - 1) * 10_000
    return BestQuoteState(
        symbol=SCOPE.symbol, venue=SCOPE.venue, update_id=index,
        exchange_ts_ms=exchange, received_ts_ms=exchange + 25,
        bid_price=bid, bid_qty=Decimal(1), ask_price=bid + TICK, ask_qty=Decimal(1),
    )


def _events(intervals: int = 119, *, degraded_at: int | None = None) -> list[OrderBookEvent]:
    quotes = [_quote(0, Decimal("100.00"))]
    for index in range(1, intervals + 2):
        quotes.append(_quote(index, Decimal("100.01") if index % 2 else Decimal("100.00")))
    events = []
    for index in range(intervals + 1):
        previous, current = quotes[index], quotes[index + 1]
        quality = "bootstrap" if index == degraded_at else "exact_feed"
        events.append(OrderBookEvent(
            previous, current, event_contribution(previous, current), quality,
        ))
    return events


def _tick() -> TickEvidence:
    return TickEvidence(
        scope=SCOPE, size=TICK, price_unit="USDT", source="synthetic fixture",
        version="fixture-ticks-v1", observed_at_ms=BASE - 1_000,
    )


def _slice(events: list[OrderBookEvent], *, kind: str = "fixture", read_at_ms: int | None = None,
           watermark: str = "fixture:alternating-v1") -> TapeSlice:
    cutoff = read_at_ms or events[-1].current.exchange_ts_ms + 500
    return TapeSlice(
        kind=kind, cutoff_ms=cutoff, watermark=watermark,
        rows=tuple(TapeRow(event, event.current.received_ts_ms) for event in events),
    )


def _frame(intervals: int = 119, *, offline_fixture: bool = True,
           degraded_at: int | None = None, exclusions: tuple[Exclusion, ...] = ()):
    events = _events(intervals, degraded_at=degraded_at)
    read_at_ms = events[-1].current.exchange_ts_ms + 500
    return freeze_frame(
        scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
        slices=(_slice(events, read_at_ms=read_at_ms),), exclusions=exclusions,
        offline_fixture=offline_fixture,
    )


def _request(**overrides):
    fields = {
        "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
        "venue": "futures", "target_price": "101.005", "horizon": "15m",
    }
    fields.update(overrides)
    return parse_request(json.dumps(fields).encode("utf-8"))


class RequestContractTests(unittest.TestCase):
    def test_valid_request_normalizes_scope_and_echoes_defaults(self):
        request = _request(venue="perps")
        self.assertEqual(request.scope, SCOPE)
        self.assertEqual(request.to_dict(), {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.005", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 30,
            "distribution_lookback_minutes": 120,
        })

    def test_invalid_requests_are_rejected_before_frame_use(self):
        valid = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.005", "horizon": "15m",
        }
        cases = (
            ({**valid, "schema_version": 2}, "unsupported_schema_version"),
            ({**valid, "operation": "not_a_calculation"}, "unknown_operation"),
            ({**valid, "horizon": "5m"}, "unsupported_horizon"),
            ({**valid, "target_price": 101.005}, "invalid_price"),
            ({**valid, "target_price": "1e2"}, "invalid_price"),
            ({**valid, "interval_seconds": True}, "invalid_interval"),
            ({**valid, "interval_seconds": 11}, "invalid_interval"),
            ({**valid, "fit_window_minutes": 0}, "out_of_range"),
            ({**valid, "unknown": 1}, "unknown_field"),
            ({k: v for k, v in valid.items() if k != "symbol"}, "missing_field"),
        )
        for fields, code in cases:
            with self.subTest(code=code, fields=fields):
                with self.assertRaises(InvalidRequest) as raised:
                    parse_request(json.dumps(fields).encode("utf-8"))
                self.assertEqual(raised.exception.code, code)
                self.assertEqual(validation_error(raised.exception)["error"]["code"], code)

        duplicate = json.dumps(valid).replace(
            '"horizon": "15m"', '"horizon": "15m", "horizon": "15m"').encode("utf-8")
        with self.assertRaises(InvalidRequest) as raised:
            parse_request(duplicate)
        self.assertEqual(raised.exception.code, "duplicate_field")
        with self.assertRaises(InvalidRequest) as raised:
            parse_request(b"{" + b" " * (8 * 1024) + b"}")
        self.assertEqual(raised.exception.code, "invalid_request_size")
        with self.assertRaises(InvalidRequest) as raised:
            parse_request(b'{"schema_version": NaN}')
        self.assertEqual(raised.exception.code, "invalid_json_number")


class FrozenFrameTests(unittest.TestCase):
    def test_frame_identity_is_order_independent_and_replayable(self):
        events = _events()
        read_at_ms = events[-1].current.exchange_ts_ms + 500
        first = freeze_frame(
            scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
            slices=(_slice(events, read_at_ms=read_at_ms),), offline_fixture=True,
        )
        second = freeze_frame(
            scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
            slices=(_slice(list(reversed(events)), read_at_ms=read_at_ms),),
            offline_fixture=True,
        )
        self.assertEqual(first.snapshot_id, second.snapshot_id)
        self.assertEqual(first.events, tuple(events))
        self.assertEqual(first.duplicates, 0)
        self.assertEqual(first.anchor.current.update_id, 120)

    def test_durable_first_deduplication_and_conflict_refusal(self):
        events = _events()
        read_at_ms = events[-1].current.exchange_ts_ms + 500
        merged = freeze_frame(
            scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
            slices=(
                _slice(events, kind="redis", read_at_ms=read_at_ms, watermark="redis:1"),
                _slice(events, kind="postgres", read_at_ms=read_at_ms, watermark="postgres:1"),
            ),
            offline_fixture=True,
        )
        self.assertEqual(len(merged.events), len(events))
        self.assertEqual(merged.duplicates, len(events))
        self.assertEqual([source.kind for source in merged.sources], ["postgres", "redis"])

        conflict = list(events)
        current = conflict[10].current
        conflict[10] = OrderBookEvent(
            conflict[10].previous,
            type(current)(**{**current.__dict__, "bid_qty": Decimal(2)}),
            event_contribution(conflict[10].previous,
                               type(current)(**{**current.__dict__, "bid_qty": Decimal(2)})),
        )
        with self.assertRaisesRegex(ValueError, "conflicting_tape_rows"):
            freeze_frame(
                scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
                slices=(
                    _slice(events, kind="postgres", read_at_ms=read_at_ms, watermark="postgres:1"),
                    _slice(conflict, kind="redis", read_at_ms=read_at_ms, watermark="redis:1"),
                ),
                offline_fixture=True,
            )

    def test_late_rows_and_wrong_tick_grid_are_not_admitted(self):
        events = _events()
        read_at_ms = events[-1].current.exchange_ts_ms + 500
        late = TapeRow(events[0], read_at_ms + 1)
        source = TapeSlice(
            kind="fixture", cutoff_ms=read_at_ms, watermark="fixture:late",
            rows=(late, *(TapeRow(event, event.current.received_ts_ms) for event in events[1:])),
        )
        frame = freeze_frame(
            scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
            slices=(source,), offline_fixture=True,
        )
        self.assertEqual(len(frame.events), len(events) - 1)
        self.assertEqual(frame.sources[0].returned_rows, len(events))
        self.assertEqual(frame.sources[0].eligible_rows, len(events) - 1)

        wrong_tick = TickEvidence(
            scope=SCOPE, size=Decimal("0.10"), price_unit="USDT", source="synthetic fixture",
            version="wrong-tick", observed_at_ms=BASE - 1_000,
        )
        with self.assertRaisesRegex(ValueError, "tick_grid_mismatch"):
            freeze_frame(
                scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=wrong_tick,
                slices=(_slice(events, read_at_ms=read_at_ms),), offline_fixture=True,
            )

    def test_bootstrap_previous_quote_keeps_its_explicit_boundary(self):
        events = _events()
        boundary = events[10]
        previous = BestQuoteState(
            symbol=SCOPE.symbol, venue=SCOPE.venue, update_id=boundary.previous.update_id,
            exchange_ts_ms=0, received_ts_ms=boundary.previous.received_ts_ms,
            bid_price=boundary.previous.bid_price, bid_qty=boundary.previous.bid_qty,
            ask_price=boundary.previous.ask_price, ask_qty=boundary.previous.ask_qty,
        )
        events[10] = OrderBookEvent(
            previous, boundary.current, event_contribution(previous, boundary.current),
            "bootstrap",
        )
        read_at_ms = events[-1].current.exchange_ts_ms + 500
        frame = freeze_frame(
            scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
            slices=(_slice(events, read_at_ms=read_at_ms),), offline_fixture=True,
        )
        self.assertEqual(frame.events[10].previous.exchange_ts_ms, 0)
        self.assertEqual(frame.events[10].source_quality, "bootstrap")
        self.assertIn("capture_boundary", {span.reason for span in frame.exclusions})

        ordinary = list(events)
        ordinary[10] = OrderBookEvent(
            previous, boundary.current, event_contribution(previous, boundary.current),
            "exact_feed",
        )
        with self.assertRaisesRegex(ValueError, "invalid_quote_order"):
            freeze_frame(
                scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
                slices=(_slice(ordinary, read_at_ms=read_at_ms),), offline_fixture=True,
            )

    def test_missing_quote_transition_becomes_an_explicit_exclusion(self):
        events = _events()
        prior = events[9].current
        changed = BestQuoteState(
            symbol=SCOPE.symbol, venue=SCOPE.venue, update_id=prior.update_id,
            exchange_ts_ms=prior.exchange_ts_ms, received_ts_ms=prior.received_ts_ms,
            bid_price=prior.bid_price, bid_qty=Decimal(2),
            ask_price=prior.ask_price, ask_qty=prior.ask_qty,
        )
        current = events[10].current
        events[10] = OrderBookEvent(
            changed, current, event_contribution(changed, current), "exact_feed",
        )
        read_at_ms = events[-1].current.exchange_ts_ms + 500
        frame = freeze_frame(
            scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
            slices=(_slice(events, read_at_ms=read_at_ms),), offline_fixture=True,
        )
        self.assertIn("missing_quote_transition", {span.reason for span in frame.exclusions})

    def test_registered_tick_evidence_uses_the_corrected_version(self):
        evidence = registered_tick_evidence(SCOPE)
        self.assertEqual((evidence.size, evidence.price_unit, evidence.version),
                         (Decimal("0.01"), "USDT", "ticks-v2"))
        self.assertEqual(evidence.source, "https://fapi.binance.com/fapi/v1/exchangeInfo")

    def test_frame_document_round_trips_and_detects_tampering(self):
        frame = _frame()
        restored = frame_from_bytes(frame_to_bytes(frame))
        self.assertEqual(restored.snapshot_id, frame.snapshot_id)
        self.assertEqual(evaluate(_request(), restored).to_bytes(),
                         evaluate(_request(), frame).to_bytes())

        document = frame_to_document(frame)
        document["sources"][0]["watermark"] = "tampered"
        with self.assertRaisesRegex(ValueError, "snapshot_id_mismatch"):
            frame_from_document(document)

        duplicate = json.dumps(frame_to_document(frame)).replace(
            '"scope":', '"scope": {}, "scope":', 1).encode("utf-8")
        with self.assertRaisesRegex(ValueError, "invalid_frame_document"):
            frame_from_bytes(duplicate)


class OFIExceedanceTests(unittest.TestCase):
    def test_119_exact_intervals_produce_a_measured_zero(self):
        frame = _frame()
        envelope = evaluate(_request(), frame)
        self.assertEqual(envelope.status, "ok")
        self.assertIsNone(envelope.reason)
        self.assertEqual(envelope.coverage["live_eligible"], False)
        self.assertEqual(envelope.coverage["continuity"], "not_attested")
        self.assertEqual(envelope.coverage["distribution"]["usable_windows"], 30)
        self.assertEqual(envelope.coverage["fit"]["observations"], 119)
        result = envelope.result
        self.assertEqual(result["reference_mid"], "100.005")
        self.assertEqual(result["delta_ticks"], "100")
        self.assertLess(abs(Decimal(result["required_ofi"]) - Decimal(200)), Decimal("1e-45"))
        self.assertEqual(result["exceedance"], "0")
        self.assertEqual(result["hits"], 0)
        self.assertEqual(result["usable_windows"], 30)
        self.assertEqual(result["fit_status"], "validated")
        self.assertLess(abs(Decimal(result["fit_beta"]) - Decimal("0.5")), Decimal("1e-45"))
        self.assertEqual(result["fit_observations"], 119)
        self.assertEqual(result["band_semantics"],
                         "beta_standard_error_sensitivity_not_price_confidence")
        self.assertEqual(result["arithmetic_precision"], 50)
        self.assertEqual(result["rounding"], "none")
        self.assertEqual(result["route_b"], {
            "status": "unavailable", "reason": "insufficient_prior_blocks", "result": None,
        })
        self.assertEqual(result["semantics"], "empirical_ofi_exceedance")
        self.assertLessEqual(len(envelope.to_bytes()), 16 * 1024)
        self.assertEqual(envelope.to_bytes(), evaluate(_request(), frame).to_bytes())

    def test_118_intervals_and_one_hour_are_insufficient_not_zero(self):
        thin = evaluate(_request(), _frame(118))
        self.assertEqual(thin.status, "insufficient")
        self.assertEqual(thin.reason.code, "insufficient_windows")
        self.assertEqual(thin.reason.details["usable"], 29)
        self.assertIsNone(thin.result)

        long_horizon = evaluate(_request(horizon="1h"), _frame())
        self.assertEqual(long_horizon.status, "insufficient")
        self.assertEqual(long_horizon.reason.code, "insufficient_windows")
        self.assertEqual(long_horizon.reason.details["horizon_intervals"], 360)
        self.assertEqual(long_horizon.reason.details["usable"], 0)
        self.assertIsNone(long_horizon.result)

    def test_degraded_interval_cannot_be_stitched_into_a_window(self):
        envelope = evaluate(_request(), _frame(degraded_at=10))
        self.assertEqual(envelope.status, "insufficient")
        self.assertEqual(envelope.reason.code, "insufficient_windows")
        self.assertEqual(envelope.reason.details["usable"], 19)
        self.assertEqual(envelope.reason.details["degraded"], 11)

    def test_unverified_frame_bad_anchor_and_equal_target_refuse(self):
        unverified = evaluate(_request(), _frame(offline_fixture=False))
        self.assertEqual((unverified.status, unverified.reason.code),
                         ("refused", "live_continuity_unproved"))
        self.assertIsNone(unverified.result)

        bad_anchor = evaluate(_request(), _frame(degraded_at=119))
        self.assertEqual((bad_anchor.status, bad_anchor.reason.code),
                         ("refused", "anchor_not_exact_feed"))

        equal = evaluate(_request(target_price="100.005"), _frame())
        self.assertEqual((equal.status, equal.reason.code), ("refused", "target_eq_current"))

    def test_registry_and_response_budget_fail_closed(self):
        self.assertEqual(len(operation_names()), 21)
        self.assertIn("ofi_exceedance", operation_names())
        self.assertEqual(request_operation_names(), operation_names())
        self.assertTrue(registry_is_complete())
        with self.assertRaises(TypeError):
            evaluate(object(), _frame())
        envelope = evaluate(_request(), _frame())
        oversized = CalculationEnvelope(
            operation=envelope.operation, method_version=envelope.method_version,
            policy_version=envelope.policy_version, request=envelope.request,
            status="ok", reason=None, snapshot=envelope.snapshot, coverage=envelope.coverage,
            sources=envelope.sources, result={"padding": "x" * (16 * 1024)},
        )
        with self.assertRaises(ResultTooLarge):
            oversized.to_bytes()

    def test_capped_source_is_insufficient_even_with_enough_rows(self):
        events = _events()
        read_at_ms = events[-1].current.exchange_ts_ms + 500
        source = _slice(events, read_at_ms=read_at_ms)
        frame = freeze_frame(
            scope=SCOPE, read_at_ms=read_at_ms, start_ms=BASE - 1, tick=_tick(),
            slices=(TapeSlice(source.kind, source.cutoff_ms, source.watermark,
                              source.rows, capped=True),),
            offline_fixture=True,
        )
        envelope = evaluate(_request(), frame)
        self.assertEqual((envelope.status, envelope.reason.code), ("insufficient", "source_capped"))
        self.assertIsNone(envelope.result)

    def test_calculation_package_has_no_store_or_network_imports(self):
        service = Path(__file__).resolve().parents[1] / "market_service"
        forbidden = {
            "aiohttp", "asyncpg", "http", "httpx", "litellm", "redis", "requests", "socket", "urllib",
            "market_service.clients", "market_service.runtime.postgres_store",
            "market_service.runtime.redis_store", "market_service.nooa_harness",
            "market_service.substrate_worker",
        }
        imported = set()
        for path in (*service.joinpath("market_calculation").rglob("*.py"),
                     service / "commands" / "calculate.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imported.update(alias.name for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                    imported.add(node.module)
                    imported.update(f"{node.module}.{alias.name}" for alias in node.names)
        self.assertEqual({name for name in imported if any(
            name == prefix or name.startswith(prefix + ".") for prefix in forbidden
        )}, set())


if __name__ == "__main__":
    unittest.main()
