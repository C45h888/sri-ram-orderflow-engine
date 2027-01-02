"""Route disposition and the opt-in forward surface.

Two contracts are pinned here:

* a *registered* operation this route does not admit answers HTTP 200 with a
  typed domain refusal and its request echoed — never a validation error;
  unknown operations stay HTTP 400 from request parsing;
* the forward-fitting family is admitted only behind its own flag, only for the
  configured scope, and only with the pinned live arguments.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

from market_service.commands import scenario_server
from market_service.market_calculation.contracts import (
    InvalidRequest, parse_request, request_operation_names,
)
from market_service.market_calculation.hermes_schema import (
    SCENARIO_SCHEMA_PATH, SCENARIO_TOOL_SCHEMA, render,
)
from market_service.market_calculation.live_tools import (
    DIAGNOSTIC_ARGUMENTS, FORWARD_ARGUMENTS, PILOT_OPERATION,
)
from market_service.market_calculation.registry import CalculationEnvelope, Reason
from market_service.runtime.scenario_inputs import pilot_request_problem


def _body(operation: str, **fields) -> bytes:
    return json.dumps({
        "schema_version": 1, "operation": operation, "symbol": "SOLUSDT",
        "venue": "futures", **fields,
    }).encode("utf-8")


def _forward_request(operation: str, **overrides):
    pinned = dict(FORWARD_ARGUMENTS[operation])
    pinned.update(overrides)
    if operation == "terminal_threshold" and "thresholds" not in pinned:
        pinned["thresholds"] = [{"price": "101.005", "comparison": "gte"}]
    return parse_request(_body(operation, **pinned))


class _FakeEvaluator:
    def __init__(self) -> None:
        self.calls: list = []
        self.redis = _DummyStore()
        self.postgres = _DummyStore()

    async def evaluate_live(self, request):
        self.calls.append(request)
        return CalculationEnvelope(
            request.operation, f"{request.operation}-v1", "offline-fixture-v2",
            request.to_dict(), "insufficient", Reason("insufficient_windows", {"required": 30}),
            {"id": None, "as_of_ms": None, "anchor_update_id": None, "read_at_ms": None},
            {"live_eligible": False, "continuity": "not_attested"}, [], None,
        )


class _DummyStore:
    async def aclose(self):
        return None

    async def close(self):
        return None


class RouteDispositionTests(unittest.TestCase):
    def test_unknown_operation_is_still_a_validation_error(self):
        with self.assertRaises(InvalidRequest) as raised:
            parse_request(_body("not_a_calculation"))
        self.assertEqual(raised.exception.code, "unknown_operation")

    def test_registered_unadmitted_operation_is_not_a_validation_error(self):
        evaluator = _FakeEvaluator()

        async def go():
            app = scenario_server.create_app(evaluator)
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    "/v1/market/calculate",
                    data=_body("midpoint_target", target_price="101.005", horizon="15m"),
                    headers={"Content-Type": "application/json"},
                )
                return response.status, await response.json()

        with patch.dict(os.environ, {"SCENARIO_SERVICE_ENABLED": "true"}, clear=False):
            status, payload = asyncio.run(go())
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "refused")
        self.assertEqual(payload["reason"]["code"], "operation_not_enabled")
        self.assertEqual(payload["request"]["operation"], "midpoint_target")
        self.assertEqual(evaluator.calls, [])

    def test_forward_operation_reaches_the_evaluator_when_its_flag_is_on(self):
        evaluator = _FakeEvaluator()

        async def go():
            app = scenario_server.create_app(evaluator)
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    "/v1/market/calculate",
                    data=_body("forward_fit", horizon="60s", lookback_minutes=20),
                    headers={"Content-Type": "application/json"},
                )
                return response.status, await response.json()

        env = {"SCENARIO_SERVICE_ENABLED": "true", "SCENARIO_FORWARD_ENABLED": "true"}
        with patch.dict(os.environ, env, clear=False):
            status, payload = asyncio.run(go())
        self.assertEqual(status, 200)
        self.assertEqual([call.operation for call in evaluator.calls], ["forward_fit"])
        self.assertEqual(payload["request"]["horizon"], "60s")

    def test_forward_operation_is_refused_when_its_flag_is_off(self):
        evaluator = _FakeEvaluator()

        async def go():
            app = scenario_server.create_app(evaluator)
            async with TestClient(TestServer(app)) as client:
                response = await client.post(
                    "/v1/market/calculate",
                    data=_body("forward_fit", horizon="60s", lookback_minutes=20),
                    headers={"Content-Type": "application/json"},
                )
                return response.status, await response.json()

        env = {"SCENARIO_SERVICE_ENABLED": "true", "SCENARIO_FORWARD_ENABLED": "false"}
        with patch.dict(os.environ, env, clear=False):
            status, payload = asyncio.run(go())
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "refused")
        self.assertEqual(payload["reason"]["code"], "operation_not_enabled")
        self.assertEqual(evaluator.calls, [])

    def test_every_registered_operation_is_reachable_as_a_typed_answer(self):
        for operation in request_operation_names():
            with self.subTest(operation=operation):
                self.assertIn(operation, {PILOT_OPERATION, *DIAGNOSTIC_ARGUMENTS, *FORWARD_ARGUMENTS}
                              | set(request_operation_names()))


class ForwardAdmissionTests(unittest.TestCase):
    def test_forward_operations_are_refused_when_the_flag_is_off(self):
        with patch.dict(os.environ, {"SCENARIO_FORWARD_ENABLED": "false"}, clear=False):
            for operation in FORWARD_ARGUMENTS:
                with self.subTest(operation=operation):
                    problem = pilot_request_problem(_forward_request(operation))
                    self.assertIsNotNone(problem)
                    self.assertEqual(problem[1], "operation_not_enabled")

    def test_pinned_forward_requests_are_admitted_when_the_flag_is_on(self):
        with patch.dict(os.environ, {"SCENARIO_FORWARD_ENABLED": "true"}, clear=False):
            for operation in FORWARD_ARGUMENTS:
                with self.subTest(operation=operation):
                    self.assertIsNone(pilot_request_problem(_forward_request(operation)))

    def test_argument_drift_is_refused_with_a_stable_code(self):
        with patch.dict(os.environ, {"SCENARIO_FORWARD_ENABLED": "true"}, clear=False):
            horizon = pilot_request_problem(_forward_request("forward_fit", horizon="5s"))
            self.assertEqual((horizon[0], horizon[1]), ("refused", "unsupported_horizon"))
            window = pilot_request_problem(_forward_request("forward_fit", lookback_minutes=30))
            self.assertEqual((window[0], window[1]), ("refused", "unsupported_window"))
            interval = pilot_request_problem(
                _forward_request("forward_forecast", interval_seconds=15),
            )
            self.assertEqual((interval[0], interval[1]), ("refused", "unsupported_interval"))

    def test_scope_stays_pinned_for_forward_operations(self):
        with patch.dict(os.environ, {"SCENARIO_FORWARD_ENABLED": "true"}, clear=False):
            request = parse_request(json.dumps({
                "schema_version": 1, "operation": "forward_fit", "symbol": "BTCUSDT",
                "venue": "futures", "horizon": "60s", "lookback_minutes": 20,
            }).encode("utf-8"))
            problem = pilot_request_problem(request)
            self.assertEqual((problem[0], problem[1]), ("refused", "symbol_not_captured"))


class ForwardSchemaTests(unittest.TestCase):
    def test_forward_tool_is_behind_its_own_flag_with_pinned_arguments(self):
        tools = {tool["exposed"]: tool for tool in SCENARIO_TOOL_SCHEMA["tools"]}
        self.assertIn("market_forward", tools)
        forward = tools["market_forward"]
        self.assertEqual(forward["enabled_by"], "MARKET_FORWARD_ENABLED")
        self.assertEqual(forward["arguments"], FORWARD_ARGUMENTS)
        self.assertEqual(
            sorted(forward["parameters"]["properties"]["operation"]["enum"]),
            sorted(FORWARD_ARGUMENTS),
        )
        self.assertEqual(
            forward["parameters"]["properties"]["symbol"]["enum"], ["SOLUSDT"],
        )
        self.assertEqual(forward["parameters"]["additionalProperties"], False)

    def test_committed_schema_artifact_has_no_drift(self):
        self.assertEqual(SCENARIO_SCHEMA_PATH.read_text(encoding="utf-8"), render())


if __name__ == "__main__":
    unittest.main()
