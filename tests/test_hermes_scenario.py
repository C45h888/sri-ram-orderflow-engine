"""Phase 3-2 Hermes typed-scenario client and computation-route contracts."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from market_service.market_calculation import evaluate, parse_request
from market_service.market_calculation.hermes_schema import SCENARIO_TOOL_SCHEMA
from tests.test_stage2b_ofi_exceedance import _frame

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "hermes" / "plugins"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, PLUGINS / name / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Hermes:
    def __init__(self):
        self.tools = {}
        self.middleware = []
        self.platform = "telegram"

    def session_surface(self):
        return self.platform

    def register_tool(self, **spec):
        self.tools[spec["name"]] = spec

    def register_middleware(self, kind, callback):
        assert kind == "tool_execution"
        self.middleware.append(callback)


class _ScenarioService(BaseHTTPRequestHandler):
    requests = []
    responses = []

    def do_POST(self):  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.__class__.requests.append((self.path, body))
        status, payload = self.__class__.responses.pop(0)
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *_args):
        pass


class _Server:
    def __init__(self, responses):
        self.responses = responses

    def __enter__(self):
        _ScenarioService.requests = []
        _ScenarioService.responses = list(self.responses)
        self.server = HTTPServer(("127.0.0.1", 0), _ScenarioService)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return f"http://127.0.0.1:{self.server.server_port}"

    def __exit__(self, *_args):
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()


def _request():
    return {
        "operation": "ofi_exceedance", "symbol": "SOLUSDT", "venue": "futures",
        "target_price": "101.0500", "horizon": "15m",
    }


def _scenario_wire_request():
    return {
        **_request(), "schema_version": 1, "target_price": "101.05",
        "interval_seconds": 10, "fit_window_minutes": 20,
        "distribution_lookback_minutes": 20,
    }


def _reply(request, *, intervals=119):
    typed = parse_request(json.dumps(request).encode("utf-8"))
    return evaluate(typed, _frame(intervals)).to_dict()


class ScenarioSchemaTests(unittest.TestCase):
    def test_shipped_scenario_schema_is_generated_from_contract_owner(self):
        shipped = json.loads(
            (PLUGINS / "market" / "scenario_schemas.json").read_text(encoding="utf-8")
        )
        self.assertEqual(shipped, SCENARIO_TOOL_SCHEMA)
        tools = {tool["exposed"]: tool for tool in SCENARIO_TOOL_SCHEMA["tools"]}
        # Contract change: the opt-in forward surface is a third tool. It stays
        # behind its own flag, so the model-facing inventory still only grows
        # when an operator enables it.
        self.assertEqual(
            set(tools), {"market_scenario", "market_diagnostics", "market_forward"},
        )
        self.assertEqual(tools["market_scenario"]["enabled_by"], "MARKET_SCENARIO_ENABLED")
        self.assertEqual(tools["market_diagnostics"]["enabled_by"], "MARKET_DIAGNOSTICS_ENABLED")
        self.assertEqual(tools["market_forward"]["enabled_by"], "MARKET_FORWARD_ENABLED")
        self.assertEqual(
            len({tool["enabled_by"] for tool in tools.values()}), len(tools),
        )
        forward_params = tools["market_forward"]["parameters"]
        self.assertFalse(forward_params["additionalProperties"])
        self.assertEqual(
            set(forward_params["properties"]),
            {"operation", "symbol", "venue", "thresholds"},
        )
        # thresholds belongs to terminal_threshold only, so it must stay optional.
        self.assertEqual(
            set(forward_params["required"]), {"operation", "symbol", "venue"},
        )
        self.assertEqual(
            forward_params["properties"]["operation"]["enum"],
            ["forward_features", "forward_pairs", "forward_fit", "forward_distribution",
             "forward_forecast", "terminal_threshold"],
        )
        params = tools["market_scenario"]["parameters"]
        self.assertFalse(params["additionalProperties"])
        self.assertEqual(params["properties"]["operation"]["enum"], ["ofi_exceedance"])
        self.assertEqual(params["properties"]["symbol"]["enum"], ["SOLUSDT"])
        self.assertEqual(params["properties"]["venue"]["enum"], ["futures"])
        self.assertEqual(params["properties"]["horizon"]["enum"], ["15m"])
        diagnostic_params = tools["market_diagnostics"]["parameters"]
        self.assertFalse(diagnostic_params["additionalProperties"])
        self.assertEqual(
            set(diagnostic_params["properties"]), {"operation", "symbol", "venue"})
        self.assertEqual(
            diagnostic_params["properties"]["operation"]["enum"],
            ["ofi_intervals", "average_depth", "observations", "price_impact_fit"],
        )
        self.assertIn("average_depth", tools["market_diagnostics"]["arguments"])
        self.assertNotIn("expires_at_ms", tools["market_diagnostics"]["result_fields"]["average_depth"])


class ScenarioPluginTests(unittest.TestCase):
    def setUp(self):
        self.market = _load("market")
        os.environ.pop("MARKET_SCENARIO_ENABLED", None)
        os.environ.pop("MARKET_DIAGNOSTICS_ENABLED", None)
        os.environ.pop("MARKET_SCENARIO_URL", None)

    def _register(self, flag="true", *, diagnostics="false"):
        hermes = _Hermes()
        with patch.dict(os.environ, {
            "MARKET_SCENARIO_ENABLED": flag,
            "MARKET_DIAGNOSTICS_ENABLED": diagnostics,
        }):
            self.market.register(hermes)
        return hermes

    def test_registration_is_separate_and_default_off(self):
        off = self._register("false")
        self.assertEqual(set(off.tools), {"market_read"})
        on = self._register("true")
        self.assertEqual(set(on.tools), {"market_read", "market_scenario"})
        self.assertEqual(on.tools["market_scenario"]["toolset"], "market")
        self.assertEqual(on.tools["market_scenario"]["schema"]["parameters"]["required"],
                         ["operation", "symbol", "venue", "target_price", "horizon"])

    def test_diagnostics_registration_is_independent_and_default_off(self):
        only_diagnostics = self._register("false", diagnostics="true")
        self.assertEqual(set(only_diagnostics.tools), {"market_read", "market_diagnostics"})
        both = self._register("true", diagnostics="true")
        self.assertEqual(
            set(both.tools), {"market_read", "market_scenario", "market_diagnostics"})
        self.assertEqual(both.tools["market_diagnostics"]["toolset"], "market")
        self.assertEqual(
            both.tools["market_diagnostics"]["schema"]["parameters"]["required"],
            ["operation", "symbol", "venue"],
        )

    def test_successful_typed_call_normalizes_price_and_returns_identity(self):
        hermes = self._register()
        outgoing = _scenario_wire_request()
        reply = _reply(outgoing)
        self.assertEqual(reply["status"], "ok")
        delivery_ns = reply["snapshot"]["read_at_ms"] * 1_000_000
        with _Server([(200, reply)]) as base, patch.dict(
            os.environ, {"MARKET_SCENARIO_ENABLED": "true", "MARKET_SCENARIO_URL": base},
        ), patch("time.time_ns", return_value=delivery_ns):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tool"], "market_scenario")
        self.assertEqual(result["request"], outgoing)
        self.assertEqual(result["result"], reply["result"])
        self.assertEqual(_ScenarioService.requests, [("/v1/market/calculate", outgoing)])
        self.assertFalse(result["historical"])
        self.assertEqual(result["delivery"]["label"], "current_at_delivery")

    def test_expired_result_is_marked_historical_without_moving_anchor(self):
        hermes = self._register()
        reply = _reply(_scenario_wire_request())
        delivery_ns = (reply["result"]["expires_at_ms"] + 1) * 1_000_000
        with _Server([(200, reply)]) as base, patch.dict(
            os.environ, {"MARKET_SCENARIO_ENABLED": "true", "MARKET_SCENARIO_URL": base},
        ), patch("time.time_ns", return_value=delivery_ns):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertTrue(result["historical"])
        self.assertEqual(result["delivery"]["label"], "historical")
        self.assertEqual(result["snapshot"], reply["snapshot"])

    def test_domain_refusal_and_malformed_identity_are_typed_errors(self):
        hermes = self._register()
        outgoing = _scenario_wire_request()
        refused = _reply(outgoing, intervals=118)
        with _Server([(200, refused)]) as base, patch.dict(
            os.environ, {"MARKET_SCENARIO_ENABLED": "true", "MARKET_SCENARIO_URL": base},
        ):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertEqual(result["status"], "insufficient")
        self.assertEqual(result["reason"]["code"], "insufficient_windows")
        self.assertIsNone(result["result"])

        mismatch = _reply(outgoing)
        mismatch["request"] = {**outgoing, "target_price": "999"}
        with _Server([(200, mismatch)]) as base, patch.dict(
            os.environ, {"MARKET_SCENARIO_ENABLED": "true", "MARKET_SCENARIO_URL": base},
        ):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["reason"]["code"], "response_identity_mismatch")

    def test_success_variant_and_echo_require_exact_fields_and_types(self):
        handler = self._register().tools["market_scenario"]["handler"]
        outgoing = _scenario_wire_request()
        valid = _reply(outgoing)
        result = valid["result"]
        cases = (
            ("missing field", {"result": {k: v for k, v in result.items() if k != "exceedance"}},
             "invalid_response"),
            ("unknown field", {"result": {**result, "extra": 0}}, "invalid_response"),
            ("boolean counter", {"result": {**result, "hits": True}}, "invalid_response"),
            ("wrong version type", {"schema_version": True}, "invalid_response"),
            ("wrong echo type", {"request": {**outgoing, "interval_seconds": 10.0}},
             "response_identity_mismatch"),
            ("wrong operation", {"operation": "average_depth"}, "response_identity_mismatch"),
        )
        for label, mutation, code in cases:
            with self.subTest(label=label), _Server([(200, {**valid, **mutation})]) as base:
                with patch.dict(os.environ, {"MARKET_SCENARIO_URL": base}):
                    response = json.loads(handler(_request()))
                self.assertEqual((response["status"], response["reason"]["code"]), ("error", code))
                self.assertIsNone(response["result"])
                self.assertEqual(_ScenarioService.requests, [("/v1/market/calculate", outgoing)])

    def test_truncated_and_oversized_responses_fail_closed(self):
        hermes = self._register()
        class _Raw(BaseHTTPRequestHandler):
            body = b""
            def do_POST(self):  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(self.body)))
                self.end_headers()
                self.wfile.write(self.body)
            def log_message(self, *_args):
                pass
        valid = _reply(_scenario_wire_request())
        encoded = json.dumps(valid).encode("utf-8")
        nested = {**valid, "coverage": {"invalid": float("nan")}}
        non_finite = json.dumps(nested).encode("utf-8")
        for body, expected in (
            (b'{"schema_version":1', "invalid_response"),
            (b"x" * (16 * 1024 + 1), "response_too_large"),
            (b'{"schema_version":1,' + encoded[1:], "invalid_response"),
            (non_finite, "invalid_response"),
            (non_finite.replace(b"NaN", b"1e999"), "invalid_response"),
        ):
            _Raw.body = body
            server = HTTPServer(("127.0.0.1", 0), _Raw)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                with patch.dict(os.environ, {
                    "MARKET_SCENARIO_ENABLED": "true",
                    "MARKET_SCENARIO_URL": f"http://127.0.0.1:{server.server_port}",
                }):
                    result = json.loads(
                        hermes.tools["market_scenario"]["handler"](_request()))
            finally:
                server.shutdown()
                thread.join(timeout=2)
                server.server_close()
            self.assertEqual(result["status"], "error")
            self.assertEqual(result["reason"]["code"], expected)
            self.assertNotIn("compute", json.dumps(result))

    def test_bad_arguments_and_missing_service_fail_without_compute_fallback(self):
        hermes = self._register()
        with patch.object(self.market, "_call_scenario") as call:
            for bad, expected in (
                ({"operation": "terminal_threshold"}, "unsupported_operation"),
                ({"symbol": "BTCUSDT"}, "symbol_not_captured"),
                ({"horizon": "1h"}, "unsupported_horizon"),
                ({"target_price": "1e2"}, "invalid_price"),
                ({"target_price": 100}, "invalid_price"),
                ({"url": "http://example.com"}, "unknown_scenario_argument"),
            ):
                with self.subTest(bad=bad):
                    result = json.loads(hermes.tools["market_scenario"]["handler"]({**_request(), **bad}))
                    self.assertEqual((result["status"], result["reason"]["code"]), ("error", expected))
            call.assert_not_called()
        with patch.dict(os.environ, {"MARKET_SCENARIO_ENABLED": "true"}):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertEqual(result["reason"]["code"], "scenario_service_unconfigured")
        self.assertNotIn("compute", json.dumps(result))

    def test_diagnostics_handler_routes_each_operation_and_preserves_its_result(self):
        handler = self._register("false", diagnostics="true").tools["market_diagnostics"]["handler"]
        cases = (
            ("ofi_intervals", {"lookback_minutes": 20, "limit": 12}, "intervals"),
            ("average_depth", {"lookback_minutes": 20}, "average_depth"),
            ("observations", {"observation_window_minutes": 20, "limit": 12}, "observations"),
            ("price_impact_fit", {"fit_window_minutes": 20}, "fit"),
        )
        for operation, fixed, result_key in cases:
            with self.subTest(operation=operation):
                args = {"operation": operation, "symbol": "SOLUSDT", "venue": "futures"}
                outgoing = {**args, "schema_version": 1, "interval_seconds": 10, **fixed}
                reply = _reply(outgoing)
                self.assertEqual(reply["status"], "ok")
                with _Server([(200, reply)]) as base, patch.dict(
                    os.environ, {"MARKET_SCENARIO_URL": base},
                ):
                    response = json.loads(handler(args))
                self.assertEqual(response["status"], "ok")
                self.assertEqual(response["tool"], "market_diagnostics")
                self.assertEqual(response["request"], outgoing)
                self.assertEqual(response["result"], reply["result"])
                self.assertIn(result_key, response["result"])
                self.assertNotIn("historical", response)
                if "limit" in fixed:
                    self.assertTrue(response["result"]["details"]["capped"])
                self.assertEqual(_ScenarioService.requests, [("/v1/market/calculate", outgoing)])

    def test_diagnostics_validation_errors_and_missing_service_fail_without_compute(self):
        hermes = self._register("false", diagnostics="true")
        for bad in (
            {"operation": "ofi_exceedance"},
            {"symbol": "BTCUSDT"},
            {"extra": "x"},
        ):
            args = {"operation": "average_depth", "symbol": "SOLUSDT",
                    "venue": "futures", **bad}
            result = json.loads(hermes.tools["market_diagnostics"]["handler"](args))
            self.assertEqual(result["status"], "error")
            self.assertNotIn("compute", json.dumps(result))
        with patch.dict(os.environ, {"MARKET_DIAGNOSTICS_ENABLED": "true"}):
            result = json.loads(hermes.tools["market_diagnostics"]["handler"](
                {"operation": "average_depth", "symbol": "SOLUSDT", "venue": "futures"}))
        self.assertEqual(result["reason"]["code"], "scenario_service_unconfigured")
        self.assertEqual(result["tool"], "market_diagnostics")
        self.assertNotIn("compute", json.dumps(result))

    def test_wall_analysis_uses_calculation_route_when_configured(self):
        compute = _load("compute")
        body = {"operation": "levels", "scope": {"symbol": "SOLUSDT", "venue": "futures"},
                "params": {}, "inputs": {}}
        reply = {"status": "ok", "result": {"matched": 0, "returned": 0, "walls": []}}
        with _Server([(200, reply)]) as base, patch.dict(
            os.environ, {"MARKET_SCENARIO_URL": base, "HERMES_COMPUTE_URL": "http://127.0.0.1:9"},
        ):
            result = compute._call_wall_service(json.dumps(body).encode("utf-8"))
        self.assertEqual(result, reply)
        self.assertEqual(_ScenarioService.requests, [("/v1/market/wall", body)])

        with _Server([(200, reply)]) as base, patch.dict(
            os.environ, {"HERMES_COMPUTE_URL": base, "MARKET_SCENARIO_URL": ""},
        ):
            result = compute._call_wall_service(json.dumps(body).encode("utf-8"))
        self.assertEqual(result, reply)
        self.assertEqual(_ScenarioService.requests, [("/wall", body)])


if __name__ == "__main__":
    unittest.main()
