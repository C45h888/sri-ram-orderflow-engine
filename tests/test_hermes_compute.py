"""Hermes middleware ordering, tool boundary, and transport (no model or Docker)."""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

_PLUGINS = Path(__file__).resolve().parents[1] / "hermes" / "plugins"
_READ = {"namespace": "substrate.tape", "fields": ["mid"]}
_DATA = {"status": "ok", "data": {"mode": "view", "payload": {"mid": 100}}}


def _load(name):
    spec = importlib.util.spec_from_file_location(name, _PLUGINS / name / "__init__.py")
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

    def invoke(self, name, args, session="session-1", turn="turn-1"):
        handler = self.tools[name]["handler"]
        return json.loads(self.middleware[0](tool_name=name, args=args, next_call=handler,
                                             session_id=session, turn_id=turn))


class _SandboxStub(BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):  # noqa: N802
        args = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.requests.append((self.path, args))
        body = b'{"status":"ok","result":2,"sandbox_detail":"not forwarded"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


class ComputePluginTests(unittest.TestCase):
    def setUp(self):
        self.hermes = _Hermes()
        self.market, self.compute = _load("market"), _load("compute")
        self.market.register(self.hermes)
        self.compute.register(self.hermes)
        self.enterContext(patch.dict(os.environ, {"HERMES_COMPUTE_URL": "http://127.0.0.1:9"}))

    def read(self, args=None, response=None):
        with patch.object(self.market, "call_probe", return_value=response or _DATA):
            return self.hermes.invoke("market_read", _READ if args is None else args)

    def arguments(self, receipt=None):
        return {"code": 'result = inputs["mid"] * 0.02', "inputs": {"mid": 100},
                "compute_receipt": receipt}

    def test_registration_is_cli_and_gateway_and_separate_from_probe_schema(self):
        self.assertEqual(set(self.hermes.tools),
                         {"compute", "wall_analysis", "market_read"})
        tool = self.hermes.tools["compute"]
        self.assertEqual(tool["toolset"], "market_compute")
        self.assertEqual(tool["default_platforms"], ("telegram", "cli"))
        self.assertEqual(tool["requires_env"], ["HERMES_COMPUTE_URL"])
        self.assertEqual(tool["schema"]["parameters"]["required"],
                         ["compute_receipt", "code", "inputs"])
        wall = self.hermes.tools["wall_analysis"]
        self.assertEqual(wall["toolset"], "market_compute")
        self.assertEqual(wall["default_platforms"], ("telegram", "cli"))
        self.assertEqual(wall["requires_env"],
                         ["HERMES_COMPUTE_URL", "MARKET_PROBE_URL"])
        self.assertEqual(wall["schema"]["parameters"]["required"],
                         ["compute_receipt", "operation"])
        self.assertEqual(
            wall["schema"]["parameters"]["properties"]["operation"]["enum"],
            ["snapshot", "levels", "balance", "context"],
        )

    def test_successful_data_read_then_compute_forwards_only_code_and_inputs(self):
        with HTTPServer(("127.0.0.1", 0), _SandboxStub) as server:
            _SandboxStub.requests.clear()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                with patch.dict(os.environ, {"HERMES_COMPUTE_URL": base}):
                    read = self.read()
                    self.assertEqual(read["data"], _DATA["data"])
                    args = self.arguments(read["compute_receipt"])
                    result = self.hermes.invoke("compute", args)
                self.assertEqual(result, {"tool": "compute", "status": "ok",
                                          "derived": True, "result": 2})
                self.assertEqual(_SandboxStub.requests, [("/compute", {
                    "code": args["code"], "inputs": args["inputs"],
                })])
                bare_result = self.hermes.tools["compute"]["handler"](args)
                self.assertEqual(json.loads(bare_result)["status"], "error")
            finally:
                server.shutdown()
                thread.join(timeout=2)

    def test_cli_successful_data_read_then_compute(self):
        self.hermes.platform = "cli"
        with HTTPServer(("127.0.0.1", 0), _SandboxStub) as server:
            _SandboxStub.requests.clear()
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                with patch.dict(os.environ, {"HERMES_COMPUTE_URL": base}):
                    read = self.read()
                    self.assertIn("compute_receipt", read)
                    args = self.arguments(read["compute_receipt"])
                    result = self.hermes.invoke("compute", args)
                self.assertEqual(result, {"tool": "compute", "status": "ok",
                                          "derived": True, "result": 2})
                self.assertEqual(_SandboxStub.requests, [("/compute", {
                    "code": args["code"], "inputs": args["inputs"],
                })])
            finally:
                server.shutdown()
                thread.join(timeout=2)

    def test_compute_rejects_no_read_forgery_replay_and_context_loss(self):
        with patch.object(self.compute, "_call_sandbox") as sandbox:
            for receipt in (None, "f" * 32, "☃" * 32):
                self.assertEqual(self.hermes.invoke("compute", self.arguments(receipt))["status"],
                                 "error")
            args = self.arguments(self.read()["compute_receipt"])
            for session, turn in (("session-1", "turn-2"), ("session-2", "turn-1"),
                                  ("session-1", ""), ("", "turn-1")):
                self.assertEqual(self.hermes.invoke("compute", args, session, turn)["status"], "error")
            bare = self.hermes.tools["compute"]["handler"]
            result = json.loads(bare({**args, "turn_id": "turn-1", "session_id": "session-1"},
                                     turn_id="turn-1", session_id="session-1"))
            self.assertEqual(result["status"], "error")
            for surface in ("whatsapp", "api_server", "tui", "desktop", "acp", ""):
                self.hermes.platform = surface
                self.assertNotIn("compute_receipt", self.read())
                self.assertEqual(self.hermes.invoke("compute", args)["status"], "error")
            sandbox.assert_not_called()

    def test_metadata_failures_preview_and_null_never_issue_receipts(self):
        for mode, reply in (
            ("manifest", {"status": "ok", "data": {"mode": "manifest", "manifest": {"x": 1}}}),
            ("describe", {"status": "ok", "data": {"mode": "describe", "namespace_info": {}}}),
            ("full", {"status": "ok", "data": {"_truncated": True, "preview": "..."}}),
            ("view", {"status": "ok", "data": {"mode": "view", "payload": None}}),
            ("view", {"status": "ok", "data": {"mode": "view", "payload": {}}}),
            *(("view", {**_DATA, "status": status}) for status in ("empty", "refused", "error")),
        ):
            with self.subTest(mode=mode, reply=reply):
                self.assertNotIn("compute_receipt", self.read({**_READ, "mode": mode}, reply))
        for data in ({"mode": "view", "payload": 0}, {"mode": "view", "payload": False},
                     {"mode": "view", "rows": [{"value": 0}]}):
            self.assertIn("compute_receipt", self.read(response={"status": "ok", "data": data}))

    def test_request_sizes_finite_inputs_and_unknown_args_are_checked_before_transport(self):
        args = self.arguments(self.read()["compute_receipt"])
        with patch.object(self.compute.http.client, "HTTPConnection") as connection:
            for bad in ({"code": "λ" * 2049}, {"inputs": {}}, {"inputs": {"v": float("inf")}},
                        {"inputs": {"big": "s" * 16_384}}, {"url": "http://calculation/"}):
                with self.subTest(bad=tuple(bad)):
                    self.assertEqual(self.hermes.invoke("compute", {**args, **bad})["status"], "error")
            connection.assert_not_called()

    def test_missing_sandbox_is_an_error_with_no_local_execution(self):
        args = self.arguments(self.read()["compute_receipt"])
        with patch.object(self.compute.http.client, "HTTPConnection", side_effect=OSError):
            result = self.hermes.invoke("compute", args)
        self.assertEqual(result["status"], "error")
        self.assertIn("unavailable", result["reason"])

    def test_older_hermes_does_not_register_a_compute_tool(self):
        class OlderHermes:
            def register_tool(self, **spec):
                raise AssertionError("compute registered without a turn context")

        self.compute.register(OlderHermes())


def _probe_env(data, status="ok", reason=None):
    return {"tool": "ns.read", "status": status, "reason": reason,
            "data": data, "null_fields": [], "budget_receipt": {}}


def _list_probe_env(namespace, path, rows):
    return _probe_env({
        "namespace": namespace, "source": "redis-live", "symbol": "SOLUSDT",
        "venue": "futures", "count": 50, "mode": "view", "age_ms": 100,
        "path": path, "payload": rows,
        "slice": {"path": path, "total": len(rows), "offset": 0, "count": 50,
                  "returned": len(rows), "has_more": False, "next_offset": None,
                  "capped": False},
        "projection": {"complete": True},
    })


class _FakeProbe:
    def __init__(self):
        self.calls = []

    def __call__(self, params):
        self.calls.append(dict(params))
        namespace = params.get("namespace")
        path = params.get("path")
        if namespace == "substrate.ladders":
            if path == "output.ask_wall_ladder.zones":
                return _list_probe_env(namespace, path, [
                    {"lo": 100.0, "hi": 100.05, "n_levels": 2, "qty": 30.0,
                     "notional": 3000.0, "cum_notional": 3000.0},
                    {"lo": 100.05, "hi": 100.1, "n_levels": 1, "qty": 10.0,
                     "notional": 1000.5, "cum_notional": 4000.5},
                ])
            if path == "output.fut_absorption_ladder":
                return _list_probe_env(namespace, path, [
                    {"price": 99.8, "qty": 5.0, "cum_qty": 5.0},
                ])
            return _probe_env({
                "namespace": namespace, "source": "redis-live", "symbol": "SOLUSDT",
                "venue": "futures", "count": 5, "mode": "view", "age_ms": 100,
                "payload": {
                    "status": "healthy", "observed_at_ms": 1000,
                    "computed_at_ms": 1100, "missing_inputs": "[0 items]",
                    "output.reference.mid": 100.0,
                    "output.ask_wall_ladder.price": 100.0,
                    "output.ask_wall_ladder.hi_limit": 103.0,
                    "output.ask_wall_ladder.step": 0.05,
                    "output.ask_wall_ladder.total_qty": 500.0,
                    "output.ask_wall_ladder.total_notional": 51000.0,
                },
                "projection": {"complete": False},
            })
        if namespace == "substrate.density":
            if path == "output.book_walls.bids":
                return _list_probe_env(namespace, path, [
                    {"price": 99.5, "qty": 10.0, "notional": 995.0,
                     "spot_qty": 0.5, "fut_qty": 9.5, "spot_pct": 0.05,
                     "ratio": 19.0},
                    {"price": 99.0, "qty": 20.0, "notional": 1980.0},
                ])
            if path == "output.book_walls.asks":
                return _list_probe_env(namespace, path, [
                    {"price": 100.5, "qty": 15.0, "notional": 1507.5,
                     "spot_qty": 1.0, "fut_qty": 14.0, "spot_pct": 0.0667,
                     "ratio": 14.0},
                ])
            if path == "output.fut_top_density_bids":
                return _list_probe_env(namespace, path, [
                    {"price": 99.4, "qty": 12.0, "window_qty": 30.0,
                     "notional": 2982.0},
                ])
            return _probe_env({
                "namespace": namespace, "source": "redis-live", "symbol": "SOLUSDT",
                "venue": "futures", "count": 5, "mode": "view", "age_ms": 100,
                "payload": {
                    "status": "degraded", "observed_at_ms": 1000,
                    "computed_at_ms": 1100, "missing_inputs": "[1 items]",
                    "output.fut_keystone.keystone": 99.9,
                    "output.fut_keystone.mid": 100.0,
                    "output.fut_keystone.tight.lo": 99.85,
                    "output.fut_keystone.tight.hi": 99.95,
                    "output.spot_keystone.keystone": 99.8,
                    "output.spot_keystone.mid": 100.0,
                },
                "projection": {"complete": False},
            })
        if namespace == "analysis.wall_migration":
            return _probe_env({
                "namespace": namespace, "source": "redis-live",
                "symbol": "SOLUSDT", "venue": "futures", "count": 5,
                "mode": "full", "age_ms": 100,
                "payload": {
                    "status": "healthy", "observed_at_ms": 1000,
                    "computed_at_ms": 1100, "missing_inputs": [],
                    "output": {
                        "events": [
                            {"event": "wall_formed", "level": 99.5, "qty": 10.0},
                            {"event": "wall_absorbed", "level": "99.0",
                             "prior": 20.0, "qty": None},
                        ],
                        "walls": {"99.5": 10.0},
                        "keystone": {"keystone": 99.9},
                        "keystone_travel": 0.1,
                        "wall_band": {"bid_floor": 99.0, "entry": 99.5,
                                      "ask_target": 100.5, "atr_pct": None},
                        "densest_clusters": [{"lo": 99.4, "hi": 99.6, "qty": 10.0}],
                        "level_absorption": [{"level": 99.5, "qty": 10.0,
                                              "no_bid": False}],
                        "depth_at_keystone": 12.0,
                        "scorecard_factors": {"tbr_last_pct": None,
                                              "net_buy_ratio": 0.5},
                        "keystone_holds_scorecard": None,
                    },
                    "projection": {"complete": True},
                },
            })
        if namespace == "analysis.path_absorption":
            return _probe_env({
                "namespace": namespace, "source": "redis-live",
                "symbol": "SOLUSDT", "venue": "futures", "count": 5,
                "mode": "full", "age_ms": 100,
                "payload": {
                    "status": "healthy", "observed_at_ms": 1000,
                    "computed_at_ms": 1100, "missing_inputs": [],
                    "output": {
                        "entry": 99.5, "keystone": 99.8, "bid_floor": 99.0,
                        "fuel_ratio": {"fuel_ratio": 2.0, "verdict": "OK"},
                        "simulated_ascent": [{"level": 100.5,
                                              "asks_to_absorb": 10.0,
                                              "verdict": "BUYERS_REACH"}],
                        "simulated_descent": [{"level": 99.5,
                                               "bids_to_absorb": 5.0,
                                               "verdict": "SHORT VALID"}],
                        "fall_short_level": None,
                        "wall_concentration": {"zone": 99.5,
                                               "pct_of_required": None,
                                               "heavy_wall": False},
                        "tbr_oi_combo": None,
                    },
                    "projection": {"complete": True},
                },
            })
        if namespace == "substrate.absorption":
            if path == "output.walls":
                return _list_probe_env(namespace, path, [{
                    "price": "99.5000", "side": "bid", "size": "10.0",
                    "distance_bps": "5.0", "persistence_ms": 1000,
                    "adds": "12.0", "cancels": "2.0", "executions": "0",
                    "replenishment": "12.0", "flow_interaction": "1.0",
                    "response_ticks": None,
                }])
            if path == "output.absorption":
                return _list_probe_env(namespace, path, [{
                    "ts_ms": 900, "side": "bid", "price": "99.5000",
                    "agg_flow_against": "-5.0", "replenish_count": 3,
                    "price_response_ticks": "0.10",
                }])
            return _probe_env({
                "namespace": namespace, "source": "redis-live",
                "symbol": "SOLUSDT", "venue": "futures", "count": 5,
                "mode": "view", "age_ms": 100,
                "payload": {"status": "healthy", "observed_at_ms": 1000,
                            "computed_at_ms": 1100, "missing_inputs": []},
                "projection": {"complete": False},
            })
        raise AssertionError(f"unexpected probe call {params}")


class WallPluginTests(unittest.TestCase):
    def setUp(self):
        self.hermes = _Hermes()
        self.market, self.compute = _load("market"), _load("compute")
        self.market.register(self.hermes)
        self.compute.register(self.hermes)
        self.enterContext(patch.dict(os.environ, {
            "HERMES_COMPUTE_URL": "http://127.0.0.1:9",
            "MARKET_PROBE_URL": "http://probe:8050",
        }))
        self.probe = _FakeProbe()
        self.enterContext(patch.object(self.compute, "_probe_read", self.probe))

    def read(self):
        with patch.object(self.market, "call_probe", return_value=_DATA):
            return self.hermes.invoke("market_read", _READ)

    def wall(self, args, **kwargs):
        return self.hermes.invoke("wall_analysis", args, **kwargs)

    def test_cli_and_telegram_wall_calls_use_compacted_probe_inputs(self):
        for surface in ("cli", "telegram"):
            with self.subTest(surface=surface):
                self.hermes.platform = surface
                self.probe.calls.clear()
                receipt = self.read()["compute_receipt"]
                captured = []

                def fake_service(body):
                    captured.append(json.loads(body))
                    return {"status": "ok", "result": {"ok": True}}

                with patch.object(self.compute, "_call_wall_service", fake_service):
                    result = self.wall({"compute_receipt": receipt,
                                        "operation": "levels",
                                        "side": "ask", "band_bps": 100,
                                        "top_n": 3})
                self.assertEqual(result["status"], "ok")
                self.assertTrue(result["derived"])
                self.assertEqual(result["tool"], "wall_analysis")
                self.assertEqual(result["operation"], "levels")
                self.assertEqual(result["scope"],
                                 {"symbol": "SOLUSDT", "venue": "futures"})
                self.assertEqual(captured[0]["operation"], "levels")
                self.assertEqual(captured[0]["params"],
                                 {"side": "ask", "band_bps": 100.0,
                                  "min_notional": 0.0, "top_n": 3})
                self.assertEqual(captured[0]["inputs"]["mid"], 100.0)
                self.assertEqual(captured[0]["inputs"]["mid_source"],
                                 "substrate.ladders.output.reference.mid")
                self.assertEqual(captured[0]["inputs"]["book_walls"]["asks"][0]["price"],
                                 100.5)
                self.assertNotIn("spot_pct",
                                 captured[0]["inputs"]["book_walls"]["bids"][1])
                self.assertNotIn("output.fut_significant_levels",
                                 {call.get("path") for call in self.probe.calls})
                density = next(src for src in result["sources"]
                               if src["namespace"] == "substrate.density")
                self.assertEqual(density["status"], "degraded")
                self.assertIn("source status degraded", density["warnings"])

    def test_snapshot_and_context_fetch_published_and_derived_slices(self):
        receipt = self.read()["compute_receipt"]
        captured = []

        def fake_service(body):
            captured.append(json.loads(body))
            return {"status": "ok", "result": {"ok": True}}

        with patch.object(self.compute, "_call_wall_service", fake_service):
            snapshot = self.wall({"compute_receipt": receipt,
                                  "operation": "snapshot"})
            context = self.wall({"compute_receipt": receipt,
                                 "operation": "context"})
        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(context["status"], "ok")
        snap_inputs = captured[0]["inputs"]
        self.assertEqual(len(snap_inputs["ask_zones"]), 2)
        self.assertIn("wall_migration", snap_inputs)
        self.assertEqual(snap_inputs["wall_migration"]["events"][1]["qty"], None)
        self.assertNotIn("level_absorption", snap_inputs["wall_migration"])
        ctx_inputs = captured[1]["inputs"]
        self.assertIn("path_absorption", ctx_inputs)
        self.assertIsNone(ctx_inputs["wall_migration"]["wall_band"]["atr_pct"])
        self.assertEqual(ctx_inputs["absorption"]["walls"][0]["price"], "99.5000")
        self.assertNotIn("output.fut_significant_levels",
                         {call.get("path") for call in self.probe.calls})
        namespaces = {call.get("namespace") for call in self.probe.calls}
        self.assertIn("analysis.wall_migration", namespaces)
        self.assertIn("analysis.path_absorption", namespaces)
        self.assertIn("substrate.absorption", namespaces)

    def test_receipt_surface_and_argument_gates_fail_before_probe_or_service(self):
        with patch.object(self.compute, "_call_wall_service") as service:
            self.assertEqual(self.wall({"operation": "levels"})["status"], "error")
            self.assertEqual(self.wall({"compute_receipt": "f" * 32,
                                        "operation": "levels"})["status"], "error")
            receipt = self.read()["compute_receipt"]
            args = {"compute_receipt": receipt, "operation": "levels"}
            self.assertEqual(self.wall(args, turn="turn-2")["status"], "error")
            self.hermes.platform = "whatsapp"
            self.assertNotIn("compute_receipt", self.read())
            self.assertEqual(self.wall(args)["status"], "error")
            self.hermes.platform = "cli"
            for bad in ({"operation": "nope"}, {"operation": "levels", "top_n": 0},
                        {"operation": "levels", "top_n": True},
                        {"operation": "levels", "band_bps": 2001},
                        {"operation": "levels", "url": "http://x"}):
                self.assertEqual(self.wall({**args, **bad})["status"], "error")
            bare = json.loads(self.hermes.tools["wall_analysis"]["handler"](
                args, turn_id="turn-1", session_id="session-1"))
            self.assertEqual(bare["status"], "error")
            service.assert_not_called()

    def test_marker_and_insufficient_sources_are_reported_honestly(self):
        receipt = self.read()["compute_receipt"]
        original = self.probe

        def marker_probe(params):
            if params.get("path") == "output.book_walls.bids":
                return _list_probe_env("substrate.density", params["path"],
                                       ["__truncated__"])
            return original(params)

        with patch.object(self.compute, "_probe_read", marker_probe), \
                patch.object(self.compute, "_call_wall_service") as service:
            result = self.wall({"compute_receipt": receipt,
                                "operation": "levels"})
            self.assertEqual(result["status"], "insufficient")
            self.assertIn("truncation marker", result["reason"])
            service.assert_not_called()

        def empty_probe(params):
            namespace = params.get("namespace")
            return _probe_env({"namespace": namespace}, status="empty",
                              reason="no data persisted")

        with patch.object(self.compute, "_probe_read", empty_probe), \
                patch.object(self.compute, "_call_wall_service") as service:
            result = self.wall({"compute_receipt": receipt,
                                "operation": "balance"})
            self.assertEqual(result["status"], "insufficient")
            self.assertIn("no usable mid", result["reason"])
            self.assertIn("empty", " ".join(result.get("warnings", [])))
            service.assert_not_called()

    def test_wall_request_size_and_service_failures_are_errors(self):
        receipt = self.read()["compute_receipt"]
        huge = {"mid": 100.0, "mid_source": "x",
                "book_walls": {"bids": [], "asks": []},
                "pad": "x" * 17_000}
        with patch.object(self.compute, "_build_wall_inputs", return_value=huge), \
                patch.object(self.compute, "_call_wall_service") as service:
            result = self.wall({"compute_receipt": receipt,
                                "operation": "levels"})
            self.assertEqual(result["status"], "error")
            self.assertIn("exceeds 16 KiB", result["reason"])
            service.assert_not_called()
        for reply, expected in (
            ({"status": "insufficient", "reason": "no walls in range"}, "insufficient"),
            ({"status": "error", "reason": "bad wall input"}, "error"),
            ({"status": "ok", "result": "not-an-object"}, "error"),
        ):
            with patch.object(self.compute, "_call_wall_service", return_value=reply):
                result = self.wall({"compute_receipt": receipt,
                                    "operation": "balance"})
            self.assertEqual(result["status"], expected)
        with patch.object(self.compute.http.client, "HTTPConnection", side_effect=OSError):
            result = self.wall({"compute_receipt": receipt,
                                "operation": "balance"})
        self.assertEqual(result["status"], "error")
        self.assertIn("unavailable", result["reason"])


if __name__ == "__main__":
    unittest.main()
