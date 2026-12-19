"""Private compute ingress. It has no probe/client credentials and never evals code."""

from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

_PORT = 8060
_CODE_BYTES = 4_096
_REQUEST_BYTES = 16_384
_RESPONSE_BYTES = 8_192
_WALL_S = 5
_RUNNER = str(Path(__file__).with_name("runner.py").resolve())


def _error(reason: str) -> dict:
    return {"status": "error", "reason": reason}


def _valid(body: bytes) -> bool:
    try:
        obj = json.loads(body.decode("utf-8"))
        if not isinstance(obj, dict) or set(obj) != {"code", "inputs"}:
            return False
        code, inputs = obj["code"], obj["inputs"]
        if (not isinstance(code, str) or not code.strip() or len(code.encode()) > _CODE_BYTES
                or not isinstance(inputs, dict) or not inputs):
            return False
        json.dumps(inputs, allow_nan=False)
        return True
    except (ValueError, RecursionError):
        return False


def _collect(child: subprocess.Popen, deadline: float) -> dict:
    """Bound the bytes read *during* execution, including unexpected stdout."""
    output = bytearray()
    with selectors.DefaultSelector() as ready:
        ready.register(child.stdout, selectors.EVENT_READ)
        while True:
            if not ready.select(max(0, deadline - time.monotonic())):
                return _error("The compute calculation exceeded its time limit.")
            chunk = os.read(child.stdout.fileno(), _RESPONSE_BYTES + 1 - len(output))
            if not chunk:
                break
            output.extend(chunk)
            if len(output) > _RESPONSE_BYTES:
                return _error("The compute result exceeds 8 KiB.")
            if time.monotonic() >= deadline:
                return _error("The compute calculation exceeded its time limit.")
    if child.wait(timeout=max(0, deadline - time.monotonic())) != 0:
        return _error("Python stopped before returning a result (error or resource limit).")
    try:
        reply = json.loads(output)
        if isinstance(reply, dict) and reply.get("status") == "ok" and "result" in reply:
            json.dumps(reply["result"], allow_nan=False)
            return {"status": "ok", "result": reply["result"]}
        if isinstance(reply, dict) and reply.get("status") == "error":
            if isinstance(reply.get("reason"), str):
                return _error(reply["reason"][:200])
    except (ValueError, RecursionError):
        pass
    return _error("Python did not return a valid JSON result.")


def calculate(body: bytes) -> dict:
    if len(body) > _REQUEST_BYTES or not _valid(body):
        return _error("Expected up to 4 KiB of Python code and non-empty finite JSON inputs.")
    deadline = time.monotonic() + _WALL_S
    try:
        # An anonymous, per-call RAM file avoids a blocking stdin write to
        # the child. No filesystem scratch, mounts, or reusable job files.
        with os.fdopen(os.memfd_create("compute-input", os.MFD_CLOEXEC), "w+b") as buf:
            buf.write(body)
            buf.seek(0)
            with subprocess.Popen(
                [sys.executable, "-IB", _RUNNER], cwd="/", env={}, stdin=buf,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, close_fds=True,
            ) as child:
                try:
                    return _collect(child, deadline)
                finally:
                    if child.poll() is None:
                        child.kill()  # No descendants can survive the worker.
    except subprocess.TimeoutExpired:
        return _error("The compute calculation exceeded its time limit.")
    except (AttributeError, OSError):
        return _error("The isolated compute process is unavailable.")


class Handler(BaseHTTPRequestHandler):
    def setup(self) -> None:
        self.request.settimeout(3)
        super().setup()

    def log_message(self, *_args) -> None:
        pass  # Do not retain snippets, inputs, results, or request logs.

    def reply(self, status: int, value: dict) -> None:
        body = json.dumps(value, allow_nan=False, separators=(",", ":")).encode("ascii")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/health":
            self.reply(200, {"status": "ok"})
        else:
            self.reply(404, _error("Unknown compute route."))

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/compute":
            self.reply(404, _error("Unknown compute route."))
            return
        lengths = self.headers.get_all("Content-Length") or []
        if (len(lengths) != 1 or len(lengths[0]) > 6 or not lengths[0].isascii()
                or not lengths[0].isdigit() or self.headers.get("Transfer-Encoding")
                or self.headers.get_content_type() != "application/json"):
            self.reply(400, _error("Send a bounded JSON body with Content-Length."))
            return
        length = int(lengths[0])
        if not 0 < length <= _REQUEST_BYTES:
            self.reply(413, _error("Compute request exceeds its 16 KiB limit or is empty."))
            return
        body = self.rfile.read(length)
        if len(body) != length:
            self.reply(400, _error("Incomplete compute request."))
            return
        # HTTPServer handles one request at a time, including worker execution.
        self.reply(200, calculate(body))


def main() -> None:
    # Never listen (and never report healthy) without tested, working lockdown.
    check = calculate(json.dumps({
        "code": "import math\nresult = math.fsum(inputs['values'])",
        "inputs": {"values": [1, 2, 3]},
    }).encode())
    if check != {"status": "ok", "result": 6}:
        raise SystemExit(f"compute startup self-check failed: {check.get('reason')}")

    def stop(*_args):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    with HTTPServer(("0.0.0.0", _PORT), Handler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
