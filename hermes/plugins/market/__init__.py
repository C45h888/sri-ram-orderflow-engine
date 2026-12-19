"""Market toolset — the runtime shell's single market read tool.

``market.read`` (exposed ``market_read``) is the only market tool registered
in Hermes. Every mode reads ONE namespace through the probe's deepened
``/tool/ns.read`` reader: ``view`` (bounded scalar view), ``manifest``
(canonical child paths) or ``full`` (raw namespace root). ``namespace`` is
required in every mode.

Stdlib-only: runs inside Hermes' Python venv; holds no Redis or Postgres
credentials and reaches only ``MARKET_PROBE_URL``.
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

_SCHEMAS_PATH = Path(__file__).with_name("schemas.json")
_TIMEOUT_S = float(os.environ.get("MARKET_PROBE_TIMEOUT_S", "20"))
_TOOLSET = "market"
_TOOL_NAME = "market.read"
_MODES = ("view", "manifest", "full", "describe")


def _load_schemas() -> list[dict[str, Any]]:
    with _SCHEMAS_PATH.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        raise RuntimeError(f"{_SCHEMAS_PATH} carries no tools")
    return tools


def _probe_url() -> str:
    url = (os.environ.get("MARKET_PROBE_URL") or "").strip().rstrip("/")
    if not url:
        raise RuntimeError(
            "MARKET_PROBE_URL is not set — the market tools cannot reach the runtime")
    return url


def _error(tool: str, reason: str) -> dict[str, Any]:
    """Same envelope as a successful call, so the model sees one shape."""
    return {
        "tool": tool,
        "status": "error",
        "reason": reason,
        "data": {},
        "null_fields": [],
        "budget_receipt": {"truncated": False, "roof": 0, "mode": "compact", "chars": 0},
    }


def call_probe(tool: str, params: dict[str, Any]) -> dict[str, Any]:
    """POST one internal tool call to the probe. Transport failure -> error envelope."""
    try:
        base = _probe_url()
    except RuntimeError as exc:
        return _error(tool, str(exc))

    body = json.dumps(params or {}).encode("utf-8")
    request = urllib.request.Request(
        f"{base}/tool/{tool}",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_S) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:  # a 4xx still carries an envelope
        try:
            return json.loads(exc.read().decode("utf-8"))
        except Exception:
            return _error(tool, f"probe returned HTTP {exc.code}")
    except urllib.error.URLError as exc:
        return _error(tool, f"probe unreachable at {base}: {exc.reason}")
    except Exception as exc:  # noqa: BLE001 — a tool must never raise into the loop
        return _error(tool, f"{type(exc).__name__}: {exc}")


def _run_isolated(arguments: dict[str, Any], mode: str) -> dict[str, Any]:
    namespace = arguments.get("namespace")
    if not namespace:
        return _error(_TOOL_NAME, "`namespace` is required for every market.read mode")
    params: dict[str, Any] = {"mode": mode, "namespace": namespace}
    for key in ("symbol", "venue", "count", "offset", "path", "fields",
                "cursor", "substrate"):
        if key in arguments and arguments[key] is not None:
            params[key] = arguments[key]
    envelope = call_probe("ns.read", params)
    if isinstance(envelope, dict):
        return {**envelope, "tool": _TOOL_NAME}
    return _error(_TOOL_NAME, "probe returned an invalid envelope")


def _handler(tool: str) -> Callable[..., str]:
    # The registry invokes ``handler(args, **kwargs)`` — the arguments dict is
    # POSITIONAL (tools/registry.py).
    def handle(args: dict[str, Any] | None = None, **extra: Any) -> str:
        arguments = dict(args or {})
        arguments.update(extra)
        mode = str(arguments.get("mode") or "view").strip().lower()
        if tool != _TOOL_NAME:
            result = _error(tool, f"unknown market tool {tool!r}")
        elif mode in _MODES:
            result = _run_isolated(arguments, mode)
        else:
            result = _error(
                _TOOL_NAME,
                f"unknown mode {mode!r}; known: {', '.join(_MODES)}")
        return json.dumps(result, default=str)

    handle.__name__ = f"handle_{tool.replace('.', '_')}"
    return handle


def register(ctx: Any) -> None:
    """Wire the declared market tool into the ``market`` toolset."""
    for spec in _load_schemas():
        name = spec["name"]
        ctx.register_tool(
            name=spec.get("exposed") or name.replace(".", "_"),
            toolset=_TOOLSET,
            schema={
                "description": spec["description"],
                "parameters": spec["parameters"],
            },
            handler=_handler(name),
            description=spec["description"],
            is_async=False,
            emoji="📈",
            requires_env=["MARKET_PROBE_URL"],
        )


__all__ = ["call_probe", "register"]
