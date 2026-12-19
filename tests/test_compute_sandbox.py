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


if __name__ == "__main__":
    unittest.main()
