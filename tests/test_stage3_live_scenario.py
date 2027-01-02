"""Phase 3-2 live adapter, attestation, HTTP service and wall-route tests."""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
import yaml

from market_service.commands import scenario_server
from market_service.market_calculation import (
    CalculationEnvelope, FrozenInputs, Reason, evaluate, freeze_frame, parse_request,
)
from market_service.market_calculation.live_tools import DIAGNOSTIC_ARGUMENTS
from market_service.market_calculation.operation import LiveAttestation
from market_service.market_calculation.wall import analyze as analyze_wall
from market_service.microstructure.contracts import (
    BestQuoteState, OrderBookEvent,
)
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scenario_inputs import (
    LiveScenarioEvaluator, PILOT_SCOPE, ScenarioInputError, pilot_request_problem,
)
from market_service.runtime.surface import readable_redis_ids
from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.runtime.scope import Scope
from tests.test_stage2b_ofi_exceedance import (
    SCOPE, _events, _request, _slice, _tick,
)


def _live_frame():
    events = _events(119)
    anchor_ms = events[-1].current.exchange_ts_ms
    read_at = anchor_ms + 500
    frame = freeze_frame(
        scope=SCOPE, read_at_ms=read_at, start_ms=read_at - 1_201_000,
        tick=_tick(), slices=(_slice(events, read_at_ms=read_at),),
        offline_fixture=False,
    )
    request = _request(fit_window_minutes=20, distribution_lookback_minutes=20)
    attestation = LiveAttestation(
        scope=SCOPE, window_start_ms=anchor_ms - 1_200_000, window_end_ms=read_at,
        read_at_ms=read_at, continuity_policy="capture-continuity-v2",
    )
    return request, frame, attestation


class LiveAttestationTests(unittest.TestCase):
    def test_live_admission_requires_matching_trusted_proof(self):
        request, frame, attestation = _live_frame()
        ok = evaluate(request, frame, live_attestation=attestation)
        self.assertEqual(ok.status, "ok")
        self.assertTrue(ok.coverage["live_eligible"])
        self.assertEqual(ok.coverage["continuity"], "proven")
        missing = evaluate(request, frame)
        self.assertEqual(missing.status, "refused")
        self.assertEqual(missing.reason.code, "live_continuity_unproved")
        wrong = evaluate(
            request, frame,
            live_attestation=replace(attestation, window_start_ms=attestation.window_start_ms + 1),
        )
        self.assertEqual(wrong.status, "refused")
        wrong_scope = evaluate(
            request, frame,
            live_attestation=replace(attestation, scope=Scope("BTCUSDT", "futures")),
        )
        self.assertEqual(wrong_scope.status, "refused")

    def test_proof_may_end_before_read_clock_but_must_cover_anchor_and_lookback(self):
        request, frame, attestation = _live_frame()
        anchor_ms = frame.anchor.current.exchange_ts_ms
        earlier = replace(attestation, window_end_ms=anchor_ms)
        ok = evaluate(request, frame, live_attestation=earlier)
        self.assertEqual(ok.status, "ok")
        self.assertEqual(ok.coverage["proven_through_ms"], anchor_ms)
        self.assertEqual(ok.coverage["live_read_at_ms"], frame.read_at_ms)
        late_start = replace(attestation, window_start_ms=anchor_ms - 1_200_000 + 1)
        refused = evaluate(request, frame, live_attestation=late_start)
        self.assertEqual(refused.status, "refused")
        self.assertEqual(refused.reason.code, "live_continuity_unproved")

    def test_only_the_approved_pilot_request_is_live(self):
        request, _, _ = _live_frame()
        self.assertIsNone(pilot_request_problem(request))
        changed_horizon = _request(
            horizon="1h", fit_window_minutes=20, distribution_lookback_minutes=20,
        )
        self.assertEqual(pilot_request_problem(changed_horizon)[1], "unsupported_horizon")
        changed_scope = _request(
            symbol="BTCUSDT", fit_window_minutes=20, distribution_lookback_minutes=20,
        )
        self.assertEqual(pilot_request_problem(changed_scope)[1], "symbol_not_captured")
        changed_window = _request(
            fit_window_minutes=30, distribution_lookback_minutes=120,
        )
        self.assertEqual(pilot_request_problem(changed_window)[1], "unsupported_window")

    def test_diagnostics_are_bound_to_the_same_proven_window(self):
        for operation, fields in DIAGNOSTIC_ARGUMENTS.items():
            request = parse_request(json.dumps({
                "schema_version": 1, "operation": operation,
                "symbol": "SOLUSDT", "venue": "futures", **fields,
            }).encode())
            self.assertIsNone(pilot_request_problem(request), operation)
        wrong_window = parse_request(json.dumps({
            "schema_version": 1, "operation": "average_depth",
            "symbol": "SOLUSDT", "venue": "futures",
            "interval_seconds": 10, "lookback_minutes": 30,
        }).encode())
        self.assertEqual(pilot_request_problem(wrong_window)[1], "unsupported_window")
        wrong_limit = parse_request(json.dumps({
            "schema_version": 1, "operation": "ofi_intervals",
            "symbol": "SOLUSDT", "venue": "futures",
            "interval_seconds": 10, "lookback_minutes": 20, "limit": 13,
        }).encode())
        self.assertEqual(pilot_request_problem(wrong_limit)[1], "unsupported_limit")
        unsupported = parse_request(json.dumps({
            "schema_version": 1, "operation": "fit_evidence",
            "symbol": "SOLUSDT", "venue": "futures", "evidence_id": "ev-x",
        }).encode())
        self.assertEqual(pilot_request_problem(unsupported)[1], "operation_not_enabled")


class _FakeRedis:
    def __init__(self, status, transitions=None, events=None):
        self.status = status
        self.transitions = transitions or []
        self.events = events or []

    async def get(self, key):
        return json.dumps(self.status)

    async def xrevrange(self, key, **kwargs):
        return self.transitions

    async def xrange(self, key, **kwargs):
        return self.events

    async def aclose(self):
        return None


class _FakePg:
    async def close(self):
        return None


def _event_payload(now_ms):
    previous = BestQuoteState(
        symbol="SOLUSDT", venue="futures", update_id=10,
        exchange_ts_ms=now_ms - 500, received_ts_ms=now_ms - 450,
        bid_price=Decimal("100.0"), bid_qty=Decimal("1"),
        ask_price=Decimal("101.0"), ask_qty=Decimal("1"),
    )
    current = BestQuoteState(
        symbol="SOLUSDT", venue="futures", update_id=11,
        exchange_ts_ms=now_ms - 100, received_ts_ms=now_ms - 50,
        bid_price=Decimal("100.1"), bid_qty=Decimal("1"),
        ask_price=Decimal("101.1"), ask_qty=Decimal("1"),
    )
    return OrderBookEvent(
        previous, current, event_contribution(previous, current),
    ).to_dict()


class RedisAdapterTests(unittest.TestCase):
    def test_adapter_keys_match_the_current_market_read_surface(self):
        store = RedisRuntimeStore("redis://localhost:6379/0", "marketflow")
        evaluator = LiveScenarioEvaluator(
            redis=_FakeRedis({}), postgres=_FakePg(), scope=PILOT_SCOPE,
            redis_prefix="marketflow",
        )
        ids = {"symbol": PILOT_SCOPE.symbol, "venue": PILOT_SCOPE.venue}
        self.assertEqual(evaluator._status_key, store.key("micro.status", **ids))
        self.assertEqual(evaluator._events_key, store.key("micro.events", **ids))
        self.assertEqual(
            evaluator._status_events_key, store.key("micro.status.events", **ids),
        )
        self.assertTrue({"micro.status", "micro.events", "micro.status.events"}
                        <= readable_redis_ids())

    def test_status_and_event_read_only_uses_scoped_keys(self):
        now = 1_800_000_000_000
        status = {
            "schema_version": 1, "symbol": "SOLUSDT", "venue": "futures",
            "state": "running", "updated_at_ms": now - 1000,
        }
        payload = _event_payload(now)
        receipt = now - 50
        redis = _FakeRedis(
            status,
            transitions=[(f"{now - 500}-0", {"payload": json.dumps({
                "symbol": "SOLUSDT", "venue": "futures", "state": "running",
                "to_state": "running", "updated_at_ms": now - 500,
            })})],
            events=[(f"{receipt}-0", {"payload": json.dumps(payload)})],
        )
        evaluator = LiveScenarioEvaluator(
            redis=redis, postgres=_FakePg(), scope=PILOT_SCOPE, redis_prefix="marketflow",
        )
        rows, capped, summary = asyncio.run(evaluator._read_redis(
            start_ms=now - 1_200_000, end_ms=now,
        ))
        self.assertFalse(capped)
        self.assertEqual(len(rows), 1)
        self.assertEqual(summary["capture_status_age_ms"], 1000)
        self.assertEqual(summary["capture_transitions"]["latest_state"], "running")
        self.assertEqual(rows[0].event.current.update_id, 11)

    def test_stale_and_non_running_status_refuse(self):
        now = 1_800_000_000_000
        for status, code in (
            ({"schema_version": 1, "symbol": "SOLUSDT", "venue": "futures",
              "state": "running", "updated_at_ms": now - 20_000}, "capture_status_stale"),
            ({"schema_version": 1, "symbol": "SOLUSDT", "venue": "futures",
              "state": "gap", "updated_at_ms": now - 1000}, "capture_not_running"),
        ):
            evaluator = LiveScenarioEvaluator(
                redis=_FakeRedis(status), postgres=_FakePg(), scope=PILOT_SCOPE,
            )
            with self.assertRaises(ScenarioInputError) as raised:
                asyncio.run(evaluator._read_redis(start_ms=now - 1_200_000, end_ms=now))
            self.assertEqual(raised.exception.code, code)

    def test_status_ahead_of_read_clock_within_skew_is_tolerated(self):
        now = 1_800_000_000_000
        for delta, should_raise in ((1000, False), (6000, True)):
            status = {
                "schema_version": 1, "symbol": "SOLUSDT", "venue": "futures",
                "state": "running", "updated_at_ms": now + delta,
            }
            evaluator = LiveScenarioEvaluator(
                redis=_FakeRedis(status), postgres=_FakePg(), scope=PILOT_SCOPE,
            )
            if should_raise:
                with self.assertRaises(ScenarioInputError) as raised:
                    asyncio.run(evaluator._read_redis(
                        start_ms=now - 1_200_000, end_ms=now))
                self.assertEqual(raised.exception.code, "capture_status_invalid")
            else:
                rows, capped, summary = asyncio.run(evaluator._read_redis(
                    start_ms=now - 1_200_000, end_ms=now))
                self.assertEqual(rows, [])
                self.assertFalse(capped)
                self.assertEqual(summary["capture_status_age_ms"], 0)


class _DummyStore:
    async def aclose(self):
        return None

    async def close(self):
        return None


class _FakeEvaluator:
    def __init__(self, *, status="ok"):
        self.redis = _DummyStore()
        self.postgres = _DummyStore()
        self.status = status
        self.calls = []

    async def evaluate_live(self, request):
        self.calls.append(request)
        if self.status == "raise":
            raise RuntimeError("boom")
        result = {"exceeds": "0.5", "expires_at_ms": getattr(request, "horizon_ms", 1)} if self.status == "ok" else None
        reason = None if self.status == "ok" else Reason(
            "insufficient_windows", {"required": 30, "usable": 0},
        )
        operation = request.operation
        return CalculationEnvelope(
            operation,
            "ofi-exceedance-v2" if operation == "ofi_exceedance" else f"{operation}-v1",
            "offline-fixture-v2",
            request.to_dict(), self.status, reason,
            {"id": "snapshot-x", "as_of_ms": 1000, "anchor_update_id": 2, "read_at_ms": 1100},
            {"live_eligible": True, "continuity": "proven"}, [], result,
        )


class _SlowEvaluator(_FakeEvaluator):
    def __init__(self, delay, *, block=False):
        super().__init__()
        self.delay = delay
        self.block = block
        self.cancelled = False

    async def evaluate_live(self, request):
        self.calls.append(request)
        if self.block:
            time.sleep(self.delay)
        else:
            try:
                await asyncio.sleep(self.delay)
            except asyncio.CancelledError:
                self.cancelled = True
                raise
        return CalculationEnvelope(
            request.operation, "ofi-exceedance-v2", "offline-fixture-v2",
            request.to_dict(), "ok", None,
            {"id": "snapshot-x", "as_of_ms": 1000, "anchor_update_id": 2, "read_at_ms": 1100},
            {"live_eligible": True, "continuity": "proven"}, [],
            {"exceeds": "0.5", "expires_at_ms": 1},
        )


class ScenarioServerTests(unittest.TestCase):
    def _post(self, evaluator, path, body, *, env=None, content_type="application/json"):
        env = {"SCENARIO_SERVICE_ENABLED": "true", **(env or {})}
        async def go():
            app = scenario_server.create_app(evaluator)
            async with TestClient(TestServer(app)) as client:
                response = await client.post(path, data=body, headers={"Content-Type": content_type})
                try:
                    payload = await response.json()
                except Exception:
                    payload = None
                return response.status, payload
        with patch.dict(os.environ, env, clear=False):
            return asyncio.run(go())

    def test_valid_calculate_and_non_ok_domain_status(self):
        request = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.005", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }
        async def call():
            results = []
            for evaluator in (_FakeEvaluator(), _FakeEvaluator(status="insufficient")):
                app = scenario_server.create_app(evaluator)
                async with TestClient(TestServer(app)) as client:
                    response = await client.post("/v1/market/calculate", json=request)
                    results.append((response.status, await response.json()))
            return results
        with patch.dict(os.environ, {"SCENARIO_SERVICE_ENABLED": "true"}):
            (ok_status, ok), (insufficient_status, insufficient) = asyncio.run(call())
        self.assertEqual(ok_status, 200)
        self.assertEqual(insufficient_status, 200)
        self.assertEqual(ok["request"]["target_price"], "101.005")
        self.assertEqual(insufficient["status"], "insufficient")
        self.assertEqual(insufficient["reason"]["code"], "insufficient_windows")

    def test_validation_disabled_and_source_error_are_typed(self):
        request = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.005", "horizon": "15m",
        }
        disabled_status, disabled = self._post(
            None, "/v1/market/calculate", json.dumps(request),
            env={"SCENARIO_SERVICE_ENABLED": "false"},
        )
        self.assertEqual(disabled_status, 503)
        self.assertEqual(disabled["reason"]["code"], "service_disabled")
        bad_status, bad = self._post(
            _FakeEvaluator(), "/v1/market/calculate", "{bad",
            env={"SCENARIO_SERVICE_ENABLED": "true"},
        )
        self.assertEqual(bad_status, 400)
        self.assertEqual(bad["error"]["code"], "invalid_json")
        # Contract change: a *registered* operation this route does not admit is
        # a domain disposition, not a validation error — the evaluator owns
        # admission and answers with a typed envelope and the request echoed.
        # Unknown operations still fail parsing with HTTP 400.
        admitted_status, admitted = self._post(
            _FakeEvaluator(), "/v1/market/calculate",
            json.dumps({**request, "operation": "midpoint_target"}),
            env={"SCENARIO_SERVICE_ENABLED": "true"},
        )
        self.assertEqual(admitted_status, 200)
        self.assertEqual(admitted["operation"], "midpoint_target")
        self.assertEqual(admitted["request"]["operation"], "midpoint_target")
        failed_status, payload = self._post(
            _FakeEvaluator(status="raise"), "/v1/market/calculate",
            json.dumps(request), env={"SCENARIO_SERVICE_ENABLED": "true"},
        )
        self.assertEqual(failed_status, 500)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["reason"]["code"], "calculation_failed")

    def test_wall_route_uses_shared_calculator_and_no_store(self):
        body = {
            "operation": "balance",
            "scope": {"symbol": "SOLUSDT", "venue": "futures"},
            "params": {"band_bps": 100, "min_notional": 0, "side": "both", "top_n": 5},
            "inputs": {
                "mid": 100.0, "mid_source": "fixture",
                "book_walls": {
                    "bids": [{"price": 99.0, "qty": 1.0, "notional": 99.0}],
                    "asks": [{"price": 101.0, "qty": 1.0, "notional": 101.0}],
                },
            },
        }
        wall_status, payload = self._post(
            None, "/v1/market/wall", json.dumps(body),
            env={"SCENARIO_SERVICE_ENABLED": "true"},
        )
        self.assertEqual(wall_status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["result"]["total_wall_count"], 2)
        self.assertEqual(analyze_wall(body)["status"], "ok")

    def test_diagnostics_switch_and_health_operation_listing(self):
        async def health(diag):
            app = scenario_server.create_app(_FakeEvaluator())
            async with TestClient(TestServer(app)) as client:
                response = await client.get("/health")
                return response.status, await response.json()
        with patch.dict(os.environ, {
            "SCENARIO_SERVICE_ENABLED": "true",
            "SCENARIO_DIAGNOSTICS_ENABLED": "false",
        }):
            status, payload = asyncio.run(health(False))
        self.assertEqual(status, 200)
        self.assertEqual(payload["operations"], ["ofi_exceedance"])
        with patch.dict(os.environ, {
            "SCENARIO_SERVICE_ENABLED": "true",
            "SCENARIO_DIAGNOSTICS_ENABLED": "true",
        }):
            status, payload = asyncio.run(health(True))
        self.assertEqual(status, 200)
        self.assertEqual(payload["operations"][0], "ofi_exceedance")
        self.assertIn("average_depth", payload["operations"])

        diagnostic_request = {
            "schema_version": 1, "operation": "average_depth",
            "symbol": "SOLUSDT", "venue": "futures",
            "interval_seconds": 10, "lookback_minutes": 20,
        }
        evaluator = _FakeEvaluator()
        status, payload = self._post(
            evaluator, "/v1/market/calculate", json.dumps(diagnostic_request),
            env={"SCENARIO_SERVICE_ENABLED": "true",
                 "SCENARIO_DIAGNOSTICS_ENABLED": "false"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "refused")
        self.assertEqual(payload["reason"]["code"], "operation_not_enabled")
        self.assertEqual(evaluator.calls, [])

        status, payload = self._post(
            evaluator, "/v1/market/calculate", json.dumps(diagnostic_request),
            env={"SCENARIO_SERVICE_ENABLED": "true",
                 "SCENARIO_DIAGNOSTICS_ENABLED": "true"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(evaluator.calls[0].operation, "average_depth")

    def test_server_deadline_cancels_acquisition_and_fails_closed(self):
        evaluator = _SlowEvaluator(1.0)
        request = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.005", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }
        async def call():
            app = scenario_server.create_app(evaluator)
            async with TestClient(TestServer(app)) as client:
                resp = await client.post("/v1/market/calculate", json=request)
                return resp.status, await resp.json()
        t0 = time.monotonic()
        with patch.dict(os.environ, {
            "SCENARIO_SERVICE_ENABLED": "true",
            "SCENARIO_REQUEST_DEADLINE_S": "0.05",
        }):
            status, payload = asyncio.run(call())
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "error")
        self.assertEqual(payload["reason"]["code"], "deadline_exceeded")
        self.assertIsNone(payload["result"])
        self.assertTrue(evaluator.cancelled)

    def test_server_deadline_rejects_post_deadline_sync_result(self):
        evaluator = _SlowEvaluator(0.1, block=True)
        request = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.005", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }
        async def call():
            app = scenario_server.create_app(evaluator)
            async with TestClient(TestServer(app)) as client:
                resp = await client.post("/v1/market/calculate", json=request)
                return resp.status, await resp.json()
        with patch.dict(os.environ, {
            "SCENARIO_SERVICE_ENABLED": "true",
            "SCENARIO_REQUEST_DEADLINE_S": "0.02",
        }):
            status, payload = asyncio.run(call())
        self.assertEqual(status, 503)
        self.assertEqual(payload["reason"]["code"], "deadline_exceeded")
        self.assertIsNone(payload["result"])

    def test_request_deadline_env_falls_back_safely(self):
        for raw in ("", "not-a-number", "0", "-1", "999"):
            with patch.dict(os.environ, {"SCENARIO_REQUEST_DEADLINE_S": raw}):
                self.assertEqual(
                    scenario_server._request_deadline_s(),
                    scenario_server.DEFAULT_REQUEST_DEADLINE_S,
                )


class ComposeScenarioRouteTests(unittest.TestCase):
    def _load(self, name):
        return yaml.safe_load((Path(__file__).resolve().parents[1] / name).read_text())

    def test_isolated_service_has_only_reader_bindings_and_no_published_port(self):
        base = self._load("docker-compose.yml")
        overlay = self._load("docker-compose.scenario-service.yml")
        service = overlay["services"]["market-scenarios"]
        self.assertNotIn("ports", service)
        self.assertEqual(service["user"], "marketflow")
        self.assertTrue(service["read_only"])
        self.assertEqual(service["cap_drop"], ["ALL"])
        self.assertEqual(set(service["networks"]), {"toolplane", "store-reader"})
        self.assertNotIn("default", service["networks"])
        env = service["environment"]
        self.assertIn("scenario_reader@redis-scenario-store", env["SCENARIO_REDIS_URL"])
        self.assertIn("scenario_ro@postgres-scenario-store", env["SCENARIO_DATABASE_URL"])
        self.assertNotIn("REDIS_URL", env)
        self.assertNotIn("DATABASE_URL", env)
        self.assertNotIn("REDIS_WRITER_PASSWORD_FILE", env)
        self.assertEqual(set(service["secrets"]), {"redis_scenario_password", "pg_scenario_password"})
        self.assertNotIn("volumes", service)
        self.assertEqual(service["restart"], "${RESTART_POLICY:-no}")
        # Hermes gets only the client URL/flag, never a store credential.
        self.assertEqual(overlay["services"]["hermes"]["environment"]["MARKET_SCENARIO_URL"],
                         "http://market-scenarios:${SCENARIO_SERVICE_PORT:-8070}")
        self.assertNotIn("secrets", overlay["services"]["hermes"])
        for key in base["services"]["hermes"]["environment"]:
            self.assertNotIn("REDIS", key)
            self.assertNotIn("DATABASE", key)
        self.assertEqual(base["services"]["hermes"]["environment"]["MARKET_SCENARIO_ENABLED"],
                         "${MARKET_SCENARIO_ENABLED:-false}")

    def test_wall_calculation_source_is_identical_in_both_images(self):
        root = Path(__file__).resolve().parents[1]
        self.assertEqual(
            (root / "market_service/market_calculation/wall.py").read_text(encoding="utf-8"),
            (root / "hermes/compute/wall.py").read_text(encoding="utf-8"),
        )


if __name__ == "__main__":
    unittest.main()
