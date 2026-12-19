"""Hermes plugin tests — the toolset the runtime shell actually loads.

The plugin is stdlib-only by design (it runs inside Hermes' own venv, where
no repo package is importable), so it can be imported and exercised here
without Hermes. What these tests pin:

* the exposed name is provider-safe (no dots — OpenAI-compatible function
  names are ``[A-Za-z0-9_-]``);
* every tool lands in the ``market`` toolset;
* a handler round-trips the probe's envelope unchanged;
* a dead probe yields an error envelope of the same shape, never an
  exception into the agent loop;
* the baked ``schemas.json`` matches the declaration (drift guard).
"""

from __future__ import annotations

import importlib.util
import json
import re
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

_REPO = Path(__file__).resolve().parents[1]
_PLUGIN = _REPO / "hermes" / "plugins" / "market"
_SCHEMAS = _PLUGIN / "schemas.json"

_EXPOSED_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _load_plugin(probe_url: str | None = None):
    import os

    if probe_url is not None:
        os.environ["MARKET_PROBE_URL"] = probe_url
    spec = importlib.util.spec_from_file_location(
        "market_plugin", _PLUGIN / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


class _FakeCtx:
    def __init__(self) -> None:
        self.tools: list[dict] = []

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)
        return object()


class SchemaFileTests(unittest.TestCase):
    def test_schemas_file_matches_the_declaration(self):
        from market_service.commands import probe_schema

        self.assertEqual(_SCHEMAS.read_text(encoding="utf-8"), probe_schema.render(),
                         "schemas.json is stale — run probe_schema")

    def test_exposed_names_are_provider_safe(self):
        payload = json.loads(_SCHEMAS.read_text(encoding="utf-8"))
        for tool in payload["tools"]:
            self.assertRegex(tool["exposed"], _EXPOSED_RE, tool["name"])
            self.assertNotIn(".", tool["exposed"])
            self.assertLessEqual(len(tool["exposed"]), 64)

    def test_the_tool_keeps_its_canonical_id_for_the_probe(self):
        payload = json.loads(_SCHEMAS.read_text(encoding="utf-8"))
        self.assertEqual([t["name"] for t in payload["tools"]], ["market.read"])
        self.assertEqual(payload["tools"][0]["exposed"], "market_read")

    def test_schema_does_not_advertise_closed_surfaces(self):
        payload = json.loads(_SCHEMAS.read_text(encoding="utf-8"))
        tool = payload["tools"][0]
        enum = tool["parameters"]["properties"]["namespace"]["enum"]
        for closed in ("runs", "inference.latest", "inference.stream"):
            self.assertNotIn(closed, enum)
        self.assertNotIn("__surface__", enum)
        self.assertNotIn("runs", tool["description"])
        self.assertEqual(tool["parameters"]["required"], ["namespace"])
        self.assertEqual(tool["parameters"]["properties"]["mode"]["enum"],
                         ["view", "manifest", "full", "describe"])
        self.assertNotIn("gold", tool["description"].lower())
        self.assertNotIn("data.report", tool["description"])


class RegistrationTests(unittest.TestCase):
    def setUp(self):
        self.module = _load_plugin("http://127.0.0.1:9")
        self.ctx = _FakeCtx()
        self.module.register(self.ctx)

    def test_registers_one_tool_in_one_toolset(self):
        self.assertEqual(len(self.ctx.tools), 1)
        self.assertEqual({t["toolset"] for t in self.ctx.tools}, {"market"})

    def test_exposed_name_is_used_for_registration(self):
        self.assertEqual([t["name"] for t in self.ctx.tools], ["market_read"])

    def test_every_schema_is_an_object_with_parameters(self):
        for tool in self.ctx.tools:
            self.assertIsInstance(tool["schema"], dict)
            self.assertIsInstance(tool["schema"]["parameters"], dict)
            self.assertEqual(tool["schema"]["parameters"]["type"], "object")

    def test_every_tool_declares_the_probe_url_requirement(self):
        for tool in self.ctx.tools:
            self.assertIn("MARKET_PROBE_URL", tool["requires_env"])

    def test_handlers_are_callable_and_named(self):
        for tool in self.ctx.tools:
            self.assertTrue(callable(tool["handler"]))


class _ProbeStub(BaseHTTPRequestHandler):
    seen: dict = {}

    def do_POST(self):  # noqa: N802 — http.server API
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).seen = {"path": self.path, "body": body}
        payload = {
            "tool": self.path.rsplit("/", 1)[-1],
            "status": "ok",
            "reason": None,
            "data": {"echo": body},
            "null_fields": [],
            "budget_receipt": {"truncated": False},
        }
        encoded = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, *_args):
        return


class HandlerRoundTripTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _ProbeStub)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def test_handler_posts_the_canonical_name_and_returns_the_envelope(self):
        module = _load_plugin(self.url)
        result = module.call_probe("ns.read",
                                   {"namespace": "substrate.tape",
                                    "symbol": "SOLUSDT"})
        self.assertEqual(result["status"], "ok")
        self.assertEqual(_ProbeStub.seen["path"], "/tool/ns.read")
        self.assertEqual(_ProbeStub.seen["body"]["namespace"], "substrate.tape")

    def test_dead_probe_is_an_error_envelope_not_an_exception(self):
        module = _load_plugin("http://127.0.0.1:9")
        envelope = module.call_probe("ns.read", {"namespace": "substrate.tape",
                                                 "symbol": "SOLUSDT"})
        self.assertEqual(envelope["status"], "error")
        self.assertEqual(set(envelope), {"tool", "status", "reason", "data",
                                         "null_fields", "budget_receipt"})
        self.assertIn("probe unreachable", envelope["reason"])

    def test_missing_url_is_reported_not_raised(self):
        import os

        module = _load_plugin("http://127.0.0.1:9")
        old = os.environ.pop("MARKET_PROBE_URL", None)
        try:
            envelope = module.call_probe("ns.read", {"namespace": "substrate.tape"})
        finally:
            if old is not None:
                os.environ["MARKET_PROBE_URL"] = old
        self.assertEqual(envelope["status"], "error")
        self.assertIn("MARKET_PROBE_URL", envelope["reason"])


if __name__ == "__main__":
    unittest.main()


class HandlerSignatureTests(unittest.TestCase):
    """The registry calls ``handler(args_dict)`` positionally."""

    def test_handler_accepts_a_positional_args_dict(self):
        module = _load_plugin("http://127.0.0.1:9")
        ctx = _FakeCtx()
        module.register(ctx)
        handler = next(t["handler"] for t in ctx.tools
                       if t["name"] == "market_read")
        result = json.loads(handler({
            "mode": "view", "namespace": "substrate.tape",
            "symbol": "SOLUSDT",
        }))
        self.assertEqual(result["status"], "error")
        self.assertIn("probe unreachable", result["reason"])

    def test_handler_tolerates_no_arguments(self):
        module = _load_plugin("http://127.0.0.1:9")
        result = json.loads(module._handler("market.read")())
        self.assertEqual(result["status"], "error")

    def test_handler_isolated_mode_posts_internal_ns_read(self):
        server = HTTPServer(("127.0.0.1", 0), _ProbeStub)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            url = f"http://127.0.0.1:{server.server_address[1]}"
            module = _load_plugin(url)
            result = json.loads(module._handler("market.read")({
                "mode": "view", "namespace": "substrate.tape", "count": 3,
            }))
        finally:
            server.shutdown()
            server.server_close()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tool"], "market.read")
        self.assertEqual(_ProbeStub.seen["path"], "/tool/ns.read")
        self.assertEqual(_ProbeStub.seen["body"]["namespace"], "substrate.tape")
        self.assertEqual(_ProbeStub.seen["body"]["mode"], "view")
        self.assertEqual(_ProbeStub.seen["body"]["count"], 3)

    def test_handler_requires_namespace_in_every_mode_without_calling_probe(self):
        module = _load_plugin("http://127.0.0.1:9")
        with patch.object(module, "call_probe") as probe:
            for args in ({}, {"mode": "view"}, {"mode": "manifest"},
                         {"mode": "full"}):
                with self.subTest(args=args):
                    result = json.loads(module._handler("market.read")(args))
                    self.assertEqual(result["tool"], "market.read")
                    self.assertEqual(result["status"], "error")
                    self.assertIn("namespace", result["reason"])
                    self.assertIn("required", result["reason"])
            probe.assert_not_called()

    def test_handler_rejects_removed_report_mode_without_calling_probe(self):
        module = _load_plugin("http://127.0.0.1:9")
        with patch.object(module, "call_probe") as probe:
            for args in ({"mode": "report"},
                         {"mode": "report", "namespace": "substrate.tape"}):
                with self.subTest(args=args):
                    result = json.loads(module._handler("market.read")(args))
                    self.assertEqual(result["tool"], "market.read")
                    self.assertEqual(result["status"], "error")
                    self.assertIn("unknown mode 'report'", result["reason"])
            probe.assert_not_called()

    def test_handler_defaults_to_view_and_forwards_each_supported_mode(self):
        module = _load_plugin("http://127.0.0.1:9")
        envelope = {
            "tool": "ns.read", "status": "ok", "reason": None,
            "data": {"payload": {"mid": 100}},
            "null_fields": [], "budget_receipt": {"truncated": False},
        }
        for mode in (None, "view", "manifest", "full", "describe"):
            with self.subTest(mode=mode), patch.object(
                    module, "call_probe", return_value=envelope) as probe:
                args = {"namespace": "substrate.tape", "count": 3}
                if mode is not None:
                    args["mode"] = mode
                result = json.loads(module._handler("market.read")(args))
                probe.assert_called_once_with("ns.read", {
                    "namespace": "substrate.tape", "count": 3,
                    "mode": mode or "view",
                })
                self.assertEqual(result, {**envelope, "tool": "market.read"})

    def test_handler_forwards_fields_selector_without_changing_mode(self):
        module = _load_plugin("http://127.0.0.1:9")
        envelope = {
            "tool": "ns.read", "status": "ok", "reason": None,
            "data": {"payload": {"a": 1}},
            "null_fields": [], "budget_receipt": {"truncated": False},
        }
        with patch.object(module, "call_probe", return_value=envelope) as probe:
            result = json.loads(module._handler("market.read")({
                "namespace": "raw.latest", "fields": ["a"],
            }))
        probe.assert_called_once_with("ns.read", {
            "mode": "view", "namespace": "raw.latest", "fields": ["a"],
        })
        self.assertEqual(result["tool"], "market.read")

    def test_report_runner_is_not_available(self):
        self.assertFalse(hasattr(_load_plugin(), "_run_report"))
