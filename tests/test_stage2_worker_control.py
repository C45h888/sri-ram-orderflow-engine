"""The Stage 2A operator command uses only the scoped HTTP control seam."""

from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from textwrap import dedent
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import web
from aiohttp.test_utils import TestServer

from market_service.commands import worker_control


class WorkerControlTests(unittest.TestCase):
    def _run(self, argv, env, *, status=200, body=None, transport_error=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch("aiohttp.ClientSession") as session, \
                redirect_stdout(stdout), redirect_stderr(stderr):
            post = MagicMock(side_effect=transport_error)
            session.return_value.__aenter__.return_value = SimpleNamespace(post=post)
            response = MagicMock(status=status, json=AsyncMock(return_value=body))
            post.return_value.__aenter__.return_value = response
            code = worker_control.main(argv)
        return code, stdout.getvalue(), stderr.getvalue(), post

    def test_exec_posts_to_scoped_alias_at_configured_port_and_emits_report(self):
        report = {"symbol": "SOLUSDT", "invoked": 1, "fired": 0,
                  "reports": [{"substrate": "tape", "trigger_source": None}],
                  "dispatch_ticket": {"rule": "dispatch-allow"}}
        for bind_host in (None, "calculation-control", "custom-control"):
            with self.subTest(bind_host=bind_host):
                env = {"CALC_CONTROL_PORT": "18041",
                       "CALC_CONTROL_URL": "http://legacy-calculation:8041"}
                if bind_host is not None:
                    env["CALC_CONTROL_BIND_HOST"] = bind_host
                code, stdout, stderr, post = self._run(
                    ["invoke", "solusdt", "TAPE"], env, body=report)
                self.assertEqual((code, stderr), (0, ""))
                self.assertEqual(json.loads(stdout), report)
                post.assert_called_once_with(
                    f"http://{bind_host or 'calculation-control'}:18041/invoke",
                    json={"symbol": "SOLUSDT", "substrates": ["tape"]},
                )

    def test_default_symbol_is_first_configured_and_workers_are_omitted(self):
        code, _, _, post = self._run(["invoke"], {"SUBSTRATE_SYMBOLS": " xrpUSDT,solUSDT"})
        self.assertEqual(code, 0)
        post.assert_called_once_with("http://calculation-control:8041/invoke",
                                     json={"symbol": "XRPUSDT"})

    def test_rejected_or_unreachable_plane_returns_error_without_retry_or_fallback(self):
        for kwargs, detail in [
            ({"status": 400, "body": {"error": "not enabled"}}, "not enabled"),
            ({"transport_error": OSError("connection denied")}, "connection denied"),
        ]:
            with self.subTest(detail=detail):
                code, stdout, stderr, post = self._run(["invoke", "SOLUSDT", "tape"], {}, **kwargs)
                self.assertEqual((code, stdout), (1, ""))
                self.assertIn(detail, stderr)
                post.assert_called_once()

    def test_invalid_port_fails_before_transport(self):
        code, stdout, stderr, post = self._run(["invoke"], {"CALC_CONTROL_PORT": "65536"})
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("CALC_CONTROL_PORT", stderr)
        post.assert_not_called()

    def test_command_runs_without_nooa_in_clean_process(self):
        result = subprocess.run([sys.executable, "-c", dedent("""
            import runpy
            import sys
            from unittest.mock import AsyncMock, patch

            for name in ("nooa", "nooa_cli", "market_service.nooa_harness"):
                sys.modules[name] = None
            sys.argv = ["worker_control", "invoke", "SOLUSDT", "tape"]
            with patch("market_service.substrate_worker.control_client.request_invoke",
                       new_callable=AsyncMock, return_value={"fired": 0}) as request:
                try:
                    runpy.run_module("market_service.commands.worker_control", run_name="__main__")
                except SystemExit as exc:
                    assert exc.code == 0, exc.code
                request.assert_awaited_once()
        """)], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), {"fired": 0})


class WorkerControlTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_command_receives_report_over_http_at_non_default_port(self):
        received = []
        report = {"symbol": "SOLUSDT", "invoked": 0, "fired": 0, "reports": []}

        async def _invoke(request):
            received.append(await request.json())
            return web.json_response(report)

        app = web.Application()
        app.router.add_post("/invoke", _invoke)
        async with TestServer(app) as server:
            self.assertNotEqual(server.port, 8041)
            stdout = io.StringIO()
            with patch.dict(os.environ, {"CALC_CONTROL_BIND_HOST": server.host,
                                         "CALC_CONTROL_PORT": str(server.port)}, clear=True), \
                    redirect_stdout(stdout):
                code = await asyncio.to_thread(worker_control.main, ["invoke", "SOLUSDT", "tape"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(stdout.getvalue()), report)
            self.assertEqual(received, [{"symbol": "SOLUSDT", "substrates": ["tape"]}])


if __name__ == "__main__":
    unittest.main()
