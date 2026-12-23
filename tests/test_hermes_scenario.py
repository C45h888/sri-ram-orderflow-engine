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

from market_service.market_calculation.hermes_schema import SCENARIO_TOOL_SCHEMA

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


def _reply(request, *, status="ok", **overrides):
    result = {"exceeds": "0.5", "expires_at_ms": 9_999_999_999_999} if status == "ok" else None
    reason = None if status == "ok" else {"code": "insufficient_windows", "details": {"required": 30}}
    reply = {
        "schema_version": 1, "operation": "ofi_exceedance",
        "method_version": "ofi-exceedance-v2", "policy_version": "offline-fixture-v2",
        "request": request, "status": status, "reason": reason,
        "snapshot": {"id": "snapshot-x", "as_of_ms": 500, "anchor_update_id": 2, "read_at_ms": 550},
        "coverage": {"live_eligible": True, "continuity": "proven"},
        "sources": [], "result": result,
    }
    reply.update(overrides)
    return reply


class ScenarioSchemaTests(unittest.TestCase):
    def test_shipped_scenario_schema_is_generated_from_contract_owner(self):
        shipped = json.loads(
            (PLUGINS / "market" / "scenario_schemas.json").read_text(encoding="utf-8")
        )
        self.assertEqual(shipped, SCENARIO_TOOL_SCHEMA)
        params = SCENARIO_TOOL_SCHEMA["tools"][0]["parameters"]
        self.assertFalse(params["additionalProperties"])
        self.assertEqual(params["properties"]["operation"]["enum"], ["ofi_exceedance"])
        self.assertEqual(params["properties"]["symbol"]["enum"], ["SOLUSDT"])
        self.assertEqual(params["properties"]["venue"]["enum"], ["futures"])
        self.assertEqual(params["properties"]["horizon"]["enum"], ["15m"])


class ScenarioPluginTests(unittest.TestCase):
    def setUp(self):
        self.market = _load("market")
        os.environ.pop("MARKET_SCENARIO_ENABLED", None)
        os.environ.pop("MARKET_SCENARIO_URL", None)

    def _register(self, flag="true"):
        hermes = _Hermes()
        with patch.dict(os.environ, {"MARKET_SCENARIO_ENABLED": flag}):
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

    def test_successful_typed_call_normalizes_price_and_returns_identity(self):
        hermes = self._register()
        outgoing = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.05", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }
        reply = _reply(outgoing)
        with _Server([(200, reply)]) as base, patch.dict(
            os.environ, {"MARKET_SCENARIO_ENABLED": "true", "MARKET_SCENARIO_URL": base},
        ):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tool"], "market_scenario")
        self.assertEqual(result["request"], outgoing)
        self.assertEqual(_ScenarioService.requests, [("/v1/market/calculate", outgoing)])
        self.assertFalse(result["historical"])
        self.assertEqual(result["delivery"]["label"], "current_at_delivery")

    def test_expired_result_is_marked_historical_without_moving_anchor(self):
        hermes = self._register()
        outgoing = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.05", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }
        reply = _reply(outgoing)
        reply["result"]["expires_at_ms"] = 1
        with _Server([(200, reply)]) as base, patch.dict(
            os.environ, {"MARKET_SCENARIO_ENABLED": "true", "MARKET_SCENARIO_URL": base},
        ):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertTrue(result["historical"])
        self.assertEqual(result["delivery"]["label"], "historical")
        self.assertEqual(result["snapshot"]["as_of_ms"], 500)

    def test_domain_refusal_and_malformed_identity_are_typed_errors(self):
        hermes = self._register()
        outgoing = {
            "schema_version": 1, "operation": "ofi_exceedance", "symbol": "SOLUSDT",
            "venue": "futures", "target_price": "101.05", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }
        refused = _reply(outgoing, status="insufficient")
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

    def test_bad_arguments_and_missing_service_fail_without_compute_fallback(self):
        hermes = self._register()
        for bad in (
            {"operation": "terminal_threshold"},
            {"symbol": "BTCUSDT"},
            {"horizon": "1h"},
            {"target_price": "1e2"},
            {"target_price": 100},
            {"url": "http://example.com"},
        ):
            args = {**_request(), **bad}
            result = json.loads(hermes.tools["market_scenario"]["handler"](args))
            self.assertEqual(result["status"], "error")
        with patch.dict(os.environ, {"MARKET_SCENARIO_ENABLED": "true"}):
            result = json.loads(hermes.tools["market_scenario"]["handler"](_request()))
        self.assertEqual(result["reason"]["code"], "scenario_service_unconfigured")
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
