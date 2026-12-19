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

    def test_registration_is_gateway_only_and_separate_from_probe_schema(self):
        self.assertEqual(set(self.hermes.tools), {"compute", "market_read"})
        tool = self.hermes.tools["compute"]
        self.assertEqual(tool["toolset"], "market_compute")
        self.assertEqual(tool["default_platforms"], ("telegram",))
        self.assertEqual(tool["requires_env"], ["HERMES_COMPUTE_URL"])
        self.assertEqual(tool["schema"]["parameters"]["required"],
                         ["compute_receipt", "code", "inputs"])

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
            self.hermes.platform = "cli"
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


if __name__ == "__main__":
    unittest.main()
