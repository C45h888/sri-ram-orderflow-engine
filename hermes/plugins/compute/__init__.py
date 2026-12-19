"""Gateway client and current-turn market-read gate for the compute tool.

This plugin never runs model code. Only code and JSON inputs cross the private
compute link. The receipt gates ordering, not the accuracy or provenance of
each value the model passes in.
"""

from __future__ import annotations

import hmac
import http.client
import json
import os
import secrets
from contextlib import closing
from contextvars import ContextVar
from typing import Any
from urllib.parse import urlsplit

_URL_ENV = "HERMES_COMPUTE_URL"
_NAME = "compute"
_PLATFORM = "telegram"
_RECEIPT = "compute_receipt"
_CODE_BYTES = 4_096
_REQUEST_BYTES = 16_384
_RESPONSE_BYTES = 8_192
_DESCRIPTION = (
    "Calculate an unpublished derived value in isolated Python. First read the relevant "
    "published inputs with market_read in this turn, then pass its compute_receipt and "
    "copy the cited values into inputs. Write a small Python program assigning a JSON "
    "value to result (not print). No market access, network, files, shell or persistent "
    "state. Use the worker's published value if it already exists. Label the answer "
    "derived and cite the input paths."
)
_SCHEMA = {
    "description": _DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            _RECEIPT: {
                "type": "string",
                "description": "Copy compute_receipt from a successful market_read this turn.",
            },
            "code": {
                "type": "string",
                "maxLength": _CODE_BYTES,
                "description": (
                    "Python (not Markdown), up to 4 KiB. Read the inputs dict and assign result. "
                    "Supports math, statistics, decimal, fractions, collections, itertools, "
                    "functools, operator, bisect, heapq, and json."
                ),
            },
            "inputs": {
                "type": "object",
                "minProperties": 1,
                "description": "Named JSON values; pass only the relevant values, not whole reads.",
            },
        },
        "required": [_RECEIPT, "code", "inputs"],
        "additionalProperties": False,
    },
}


def _error(reason: str) -> str:
    return json.dumps({"tool": _NAME, "status": "error", "reason": reason})


def _call_sandbox(args: dict[str, Any]) -> str:
    code, values = args.get("code"), args.get("inputs")
    if set(args) != {_RECEIPT, "code", "inputs"} or not isinstance(code, str) or not code.strip():
        return _error("Pass only compute_receipt, non-empty Python code, and inputs.")
    if not isinstance(values, dict) or not values:
        return _error("inputs must be a non-empty JSON object.")
    try:
        if len(code.encode("utf-8")) > _CODE_BYTES:
            return _error("Python code exceeds 4 KiB.")
        # No receipt, credentials, probe URL, or other model parameters are sent.
        body = json.dumps({"code": code, "inputs": values}, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        return _error("Code and inputs must be finite, UTF-8 JSON.")
    if len(body) > _REQUEST_BYTES:
        return _error("The compute request exceeds 16 KiB; pass fewer values.")

    try:
        url = urlsplit(os.environ.get(_URL_ENV, ""))
        if (url.scheme != "http" or not url.hostname or url.port is None
                or url.username is not None or url.password is not None
                or url.path not in ("", "/") or url.query or url.fragment):
            return _error(f"The private {_URL_ENV} is not configured correctly.")
        # A fixed POST; no ambient proxy, redirect following, or model-supplied destination.
        with closing(http.client.HTTPConnection(url.hostname, url.port, timeout=8)) as conn:
            conn.request("POST", "/compute", body, {"Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                return _error(f"The compute sandbox returned HTTP {response.status}.")
            raw = response.read(_RESPONSE_BYTES + 1)
        if len(raw) > _RESPONSE_BYTES:
            return _error("The compute sandbox response exceeded its output limit.")
        reply = json.loads(raw)
        if isinstance(reply, dict) and reply.get("status") == "ok" and "result" in reply:
            return json.dumps({"tool": _NAME, "status": "ok", "derived": True,
                               "result": reply["result"]}, allow_nan=False)
        if isinstance(reply, dict) and reply.get("status") == "error":
            reason = reply.get("reason")
            if isinstance(reason, str) and reason:
                return _error(reason[:200])
    except (OSError, http.client.HTTPException):
        return _error("The compute sandbox is unavailable or timed out.")
    except (ValueError, RecursionError):
        pass
    return _error("The compute sandbox returned an invalid response.")


def _qualifying_read(args: dict[str, Any], response: Any) -> dict[str, Any] | None:
    mode = str(args.get("mode") or "view").strip().lower()
    if mode not in ("view", "full") or not isinstance(response, str):
        return None
    try:
        envelope = json.loads(response)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(envelope, dict) or envelope.get("tool") != "market.read"
            or envelope.get("status") != "ok"):
        return None
    data = envelope.get("data")
    if not isinstance(data, dict) or data.get("mode") != mode or data.get("_truncated"):
        return None
    # A preview, discovery-only response, empty collection, or null is not an
    # input. Zero and false, however, are real scalar values.
    if not any(key in data and data[key] not in (None, {}, [], "") for key in ("payload", "rows")):
        return None
    return envelope


def register(ctx: Any) -> None:
    """Require a receipt issued by this process, for this gateway session and turn."""
    if not callable(getattr(ctx, "register_middleware", None)) or not callable(
        getattr(ctx, "session_surface", None)
    ):
        return  # Unverified/older Hermes: no compute tool, not an ungated fallback.

    key = secrets.token_bytes(32)
    expected: ContextVar[str | None] = ContextVar("compute_read_receipt", default=None)

    def scope_turn(*, tool_name, args, next_call, session_id="", turn_id=""):
        if (tool_name not in ("market_read", _NAME) or not session_id or not turn_id
                or ctx.session_surface() != _PLATFORM):
            return next_call(args)
        scope = json.dumps(["compute-after-market-read-v1", session_id, turn_id]).encode()
        receipt = hmac.digest(key, scope, "sha256")[:16].hex()
        if tool_name == "market_read":
            reply = next_call(args)
            envelope = _qualifying_read(args, reply) if os.environ.get(_URL_ENV) else None
            return json.dumps({**envelope, _RECEIPT: receipt}) if envelope is not None else reply

        token = expected.set(receipt)
        try:
            return next_call(args)
        finally:
            expected.reset(token)

    def handle_compute(args: dict[str, Any] | None = None, **_extra: Any) -> str:
        # Only middleware's Hermes-owned context is trusted. Tool arguments
        # cannot supply session/turn metadata and hooks cannot fail this open.
        receipt = args.get(_RECEIPT) if isinstance(args, dict) else None
        want = expected.get()
        if (want is None or not isinstance(receipt, str) or len(receipt) != len(want)
                or not receipt.isascii() or not hmac.compare_digest(receipt, want)):
            return _error("Call market_read for the needed values first in this turn, then copy "
                          "compute_receipt into a separate compute call.")
        return _call_sandbox(args)

    ctx.register_middleware("tool_execution", scope_turn)
    ctx.register_tool(name=_NAME, toolset="market_compute", schema=_SCHEMA,
                      handler=handle_compute, description=_DESCRIPTION, is_async=False,
                      requires_env=[_URL_ENV], default_platforms=(_PLATFORM,))
