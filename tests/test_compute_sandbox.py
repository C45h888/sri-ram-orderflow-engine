"""Linux worker tests; can also be piped to Python in the built compute image."""

from __future__ import annotations

import ctypes
import importlib.util
import json
import os
import runpy
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

_FILE = globals().get("__file__", "<stdin>")
_SERVICE = (Path("/opt/compute") if _FILE == "<stdin>"
            else Path(_FILE).resolve().parents[1] / "hermes" / "compute")


def _has_worker_prerequisites():
    if not sys.platform.startswith("linux") or not hasattr(os, "memfd_create"):
        return False
    try:
        ctypes.CDLL("libseccomp.so.2")
    except OSError:
        return False
    return True


@unittest.skipUnless(_has_worker_prerequisites(), "Run in the Linux compute image with libseccomp.")
class LinuxComputeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("compute_service", _SERVICE / "server.py")
        cls.server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.server)

    def compute(self, code, **values):
        return self.server.calculate(json.dumps({"code": code,
                                                 "inputs": values or {"n": 1}}).encode())

    def wall_request(self, operation="levels", **overrides):
        base_inputs = {
            "mid": 100.0,
            "mid_source": "test",
            "book_walls": {
                "bids": [{"price": 99.5, "qty": 10.0, "notional": 995.0,
                          "spot_qty": 0.5, "fut_qty": 9.5, "ratio": 19.0}],
                "asks": [{"price": 100.5, "qty": 15.0, "notional": 1507.5}],
            },
        }
        inputs = dict(base_inputs)
        if operation == "snapshot":
            inputs.update({
                "ask_zones": [{"lo": 100.0, "hi": 100.05, "n_levels": 2,
                               "qty": 30.0, "notional": 3000.0,
                               "cum_notional": 3000.0}],
                "absorption_ladder": [{"price": 99.8, "qty": 5.0, "cum_qty": 5.0}],
                "top_density_bids": [{"price": 99.4, "qty": 12.0,
                                      "window_qty": 30.0, "notional": 2982.0}],
                "keystones": {"fut": {"keystone": 99.9, "mid": 100.0}},
                "ask_ladder": {"price": 100.0, "hi_limit": 103.0, "step": 0.05,
                               "total_qty": 500.0, "total_notional": 51000.0},
                "wall_migration": {"events": [], "walls": {"99.5": 10.0},
                                   "keystone": {"keystone": 99.9},
                                   "wall_band": {"bid_floor": 99.0, "entry": 99.5,
                                                 "ask_target": 100.5,
                                                 "atr_pct": None}},
            })
        if operation == "context":
            inputs = {"mid": 100.0, "mid_source": "test"}
            inputs.update({
                "keystones": {"fut": {"keystone": 99.9}, "spot": {"keystone": 99.8}},
                "wall_migration": {
                    "events": [{"event": "wall_absorbed", "level": "99.0",
                                "prior": 20.0, "qty": None}],
                    "walls": {"99.5": 10.0},
                    "wall_band": {"bid_floor": 99.0, "entry": 99.5,
                                  "ask_target": 100.5, "atr_pct": None},
                },
                "path_absorption": {
                    "entry": 99.5, "fuel_ratio": {"fuel_ratio": 2.0},
                    "simulated_ascent": [], "simulated_descent": [],
                    "fall_short_level": None, "tbr_oi_combo": None,
                },
                "absorption": {"walls": [{"price": "99.5", "side": "bid"}],
                               "absorption": []},
            })
        req = {
            "operation": operation,
            "scope": {"symbol": "SOLUSDT", "venue": "futures"},
            "params": {"side": "both", "band_bps": 100, "min_notional": 0, "top_n": 5},
            "inputs": inputs,
        }
        for key, value in overrides.items():
            req[key] = value
        return req

    def wall(self, req):
        return self.server.calculate_wall(json.dumps(req).encode())

    def test_exact_decimal_math_result_and_no_state(self):
        output = self.compute("from decimal import Decimal\n"
                              "print('not a result')\n"
                              "result = str(Decimal(inputs['a']) * Decimal(inputs['b']))",
                              a="123.40", b="0.02")
        self.assertEqual(output, {"status": "ok", "result": "2.4680"})
        self.assertEqual(self.compute("state = 4\nresult = state")["result"], 4)
        self.assertEqual(self.compute("result = 'state' in globals()")["result"], False)

    def test_python_error_non_finite_missing_result_and_output_cap(self):
        for code, reason in (("result = 1 / 0", "ZeroDivisionError"), ("print(42)", "Assign"),
                             ("result = float('inf')", "finite JSON"),
                             ("result = 'x' * 100_000", "8 KiB")):
            with self.subTest(code=code):
                result = self.compute(code)
                self.assertEqual(result["status"], "error")
                self.assertIn(reason, result["reason"])

    def test_address_space_and_wall_time_limit_recover(self):
        result = self.compute("result = 'x' * (128 * 1024**2)")
        self.assertEqual(result["status"], "error")
        self.assertIn("MemoryError", result["reason"])
        with patch.object(self.server, "_WALL_S", 0.25):
            result = self.compute("while True: pass")
        self.assertEqual(result["status"], "error")
        self.assertIn("time limit", result["reason"])
        self.assertEqual(self.compute("result = 42")["result"], 42)

    def test_kernel_blocks_file_io_sockets_and_process_creation(self):
        # Probe the actual kernel policy, not the Python-level import restriction.
        code = """
import errno, os, runpy, socket, sys
lock = runpy.run_path(sys.argv[1])["_lock_down"]
lock()
def spawn():
    child = os.posix_spawn('/bin/true', ['true'], {})
    os.waitpid(child, 0)

for action in [lambda: open('/etc/hostname', 'rb'), socket.socket, spawn]:
    try:
        action()
    except PermissionError as exc:
        assert exc.errno == errno.EPERM
    else:
        raise SystemExit('seccomp did not block an operation')
print('kernel blocked all operations', flush=True)
"""
        result = subprocess.run([sys.executable, "-IB", "-c", code, str(_SERVICE / "runner.py")],
                                env={}, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "kernel blocked all operations")

    def test_failed_lockdown_never_compiles_model_code(self):
        worker = runpy.run_path(str(_SERVICE / "runner.py"))["_run"]
        compile_code = Mock()
        with patch.dict(worker.__globals__, {"_lock_down": Mock(side_effect=OSError),
                                             "compile": compile_code}):
            reply = worker({"code": "result = 1", "inputs": {"n": 1}})
        self.assertEqual(reply["status"], "error")
        self.assertIn("isolation", reply["reason"])
        compile_code.assert_not_called()

    def test_empty_or_malformed_requests_do_not_start_workers(self):
        for body in (b"{}", b"not json", b'{"code":"result = 1","inputs":{"x":1e999}}',
                     b'{"code":"result = 1","inputs":{"x":1},"network":true}'):
            with self.subTest(body=body), patch.object(self.server.subprocess, "Popen") as popen:
                self.assertEqual(self.server.calculate(body)["status"], "error")
                popen.assert_not_called()

    def test_wall_operations_and_closed_validation(self):
        levels = self.wall(self.wall_request("levels"))
        self.assertEqual(levels["status"], "ok")
        result = levels["result"]
        self.assertEqual(result["matched"], 2)
        self.assertEqual([row["side"] for row in result["walls"]],
                         ["ask", "bid"])
        self.assertEqual(result["walls"][0]["distance_bps"], 50.0)
        self.assertEqual(result["walls"][1]["distance_bps"], -50.0)

        balance = self.wall(self.wall_request("balance"))["result"]
        self.assertEqual(balance["bid"]["notional"], 995.0)
        self.assertEqual(balance["ask"]["notional"], 1507.5)
        self.assertEqual(balance["net_notional"], -512.5)
        self.assertAlmostEqual(balance["bid_ask_notional_ratio"],
                               995.0 / 1507.5, places=6)

        snapshot = self.wall(self.wall_request("snapshot"))
        self.assertEqual(snapshot["status"], "ok")
        self.assertEqual(snapshot["result"]["derived"]["walls_matched"], 2)
        self.assertEqual(snapshot["result"]["derived"]["ask_ladder_nearest"][0]
                         ["lo_distance_bps"], 0.0)

        context = self.wall(self.wall_request("context"))
        self.assertEqual(context["status"], "ok")
        self.assertEqual(context["result"]["published"]["wall_migration"]
                         ["events"][0]["qty"], None)
        self.assertIsNone(context["result"]["published"]["wall_migration"]
                          ["wall_band"]["atr_pct"])
        self.assertIsNotNone(context["result"]["derived"]
                             ["keystone_distance_bps"]["fut"])
        self.assertEqual(context["result"]["derived"]["wall_band_distances"]
                         ["bid_floor"]["distance_bps"], -100.0)

        for bad in (
            {"operation": "nope"},
            {"operation": "levels", "params": {"top_n": True}},
            {"operation": "levels", "params": {"band_bps": 2001}},
            {"operation": "levels", "params": {"extra": 1}},
            {"inputs": {"mid": float("inf"), "mid_source": "x",
                        "book_walls": {"bids": [], "asks": []}}},
            {"inputs": {"mid": 100.0, "mid_source": "x",
                        "book_walls": {"bids": [{"price": 99.0, "qty": 1.0,
                                                "notional": 99.0, "bad": 1}],
                                       "asks": []}}},
        ):
            req = self.wall_request("levels")
            for key, value in bad.items():
                if key == "inputs":
                    req["inputs"] = value
                elif key == "operation":
                    req["operation"] = value
                else:
                    req[key] = value
            with self.subTest(req=req), patch.object(self.server.subprocess, "Popen") as popen:
                out = self.server.calculate_wall(json.dumps(req).encode())
                self.assertEqual(out["status"], "error")
                self.assertIn("Invalid wall analysis request", out["reason"])
                popen.assert_not_called()
        with patch.object(self.server.subprocess, "Popen") as popen:
            out = self.server.calculate_wall(b'{"operation":"levels","pad":"' + b"x" * 17_000 + b'"}')
            self.assertEqual(out["status"], "error")
            popen.assert_not_called()

    def test_wall_worker_lockdown_blocks_io_sockets_and_processes(self):
        code = """
import errno, os, runpy, socket, sys
lock = runpy.run_path(sys.argv[1])["_lock_down"]
lock()
def spawn():
    child = os.posix_spawn('/bin/true', ['true'], {})
    os.waitpid(child, 0)
for action in [lambda: open('/etc/hostname', 'rb'), socket.socket, spawn]:
    try:
        action()
    except PermissionError as exc:
        assert exc.errno == errno.EPERM
    else:
        raise SystemExit('wall seccomp did not block an operation')
print('wall kernel blocked all operations', flush=True)
"""
        result = subprocess.run(
            [sys.executable, "-IB", "-c", code, str(_SERVICE / "wall_runner.py")],
            env={}, capture_output=True, text=True, timeout=5)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "wall kernel blocked all operations")

        worker = runpy.run_path(str(_SERVICE / "wall_runner.py"))["_run"]
        with patch.dict(worker.__globals__, {"_lock_down": Mock(side_effect=OSError)}):
            reply = worker(self.wall_request("balance"))
        self.assertEqual(reply["status"], "error")
        self.assertIn("isolation", reply["reason"])


if __name__ == "__main__":
    unittest.main()
