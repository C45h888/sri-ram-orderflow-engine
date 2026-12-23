"""Phase 3-4 release-matrix row: deadline cancellation on the scenario client.

The [release matrix](docs/HERMES_STAGE3_4_RELEASE_MATRIX.md) requires proof
that a client-side deadline firing mid-call produces a typed fail-closed
error — never a hang, never a partial result returned as success, and never a
`compute` fallback. These tests run fully offline against a black-hole HTTP
server that accepts the request and never answers.
"""

from __future__ import annotations

import importlib.util
import json
import os
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PLUGINS = ROOT / "hermes" / "plugins"


def _load(module_name: str, plugin_dir: str = "market"):
    spec = importlib.util.spec_from_file_location(
        module_name, PLUGINS / plugin_dir / "__init__.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _BlackHoleHandler(BaseHTTPRequestHandler):
    """Accept the request, never answer — the client deadline must fire."""

    release = threading.Event()

    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.release.wait(timeout=30)
        try:
            self.send_response(200)
            self.end_headers()
        except OSError:
            pass

    def log_message(self, *_args):
        pass


def _request():
    return {
        "operation": "ofi_exceedance", "symbol": "SOLUSDT", "venue": "futures",
        "target_price": "101.0500", "horizon": "15m",
    }


class DeadlineCancellationTests(unittest.TestCase):
    def setUp(self):
        self.market = _load("market_plugin_deadline")
        _BlackHoleHandler.release.clear()
        self.server = HTTPServer(("127.0.0.1", 0), _BlackHoleHandler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        _BlackHoleHandler.release.set()
        self.server.shutdown()
        self.thread.join(timeout=2)
        self.server.server_close()

    def test_deadline_returns_typed_unavailable_within_budget(self):
        started = time.monotonic()
        with patch.dict(os.environ, {
            "MARKET_SCENARIO_URL": f"http://127.0.0.1:{self.server.server_port}",
            "MARKET_SCENARIO_TIMEOUT_S": "0.5",
        }):
            reply, error = self.market._call_scenario(_request())
        elapsed = time.monotonic() - started
        self.assertIsNone(reply, "a deadline must never surface a partial result")
        self.assertEqual(error, "scenario_service_unavailable")
        self.assertLess(elapsed, 5.0, f"deadline did not cancel promptly ({elapsed:.2f}s)")

    def test_handler_maps_deadline_to_typed_error_without_compute_fallback(self):
        with patch.dict(os.environ, {
            "MARKET_SCENARIO_URL": f"http://127.0.0.1:{self.server.server_port}",
            "MARKET_SCENARIO_TIMEOUT_S": "0.5",
        }):
            output = self.market._scenario_handler(dict(_request()))
        envelope = json.loads(output)
        self.assertEqual(envelope["status"], "error")
        self.assertIn("scenario_service_unavailable", output)
        self.assertNotIn("compute", output.lower().replace("scenario_service_unavailable", ""))

    def test_invalid_deadline_value_falls_back_to_default_without_crashing(self):
        # A dead port fails fast regardless of timeout; the point is that a
        # malformed MARKET_SCENARIO_TIMEOUT_S must not break the error path.
        with patch.dict(os.environ, {
            "MARKET_SCENARIO_URL": "http://127.0.0.1:1",
            "MARKET_SCENARIO_TIMEOUT_S": "not-a-number",
        }):
            reply, error = self.market._call_scenario(_request())
        self.assertIsNone(reply)
        self.assertEqual(error, "scenario_service_unavailable")

