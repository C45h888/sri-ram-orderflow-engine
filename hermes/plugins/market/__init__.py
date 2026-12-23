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
import re
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable

_SCHEMAS_PATH = Path(__file__).with_name("schemas.json")
_SCENARIO_SCHEMAS_PATH = Path(__file__).with_name("scenario_schemas.json")
_TIMEOUT_S = float(os.environ.get("MARKET_PROBE_TIMEOUT_S", "20"))
_TOOLSET = "market"
_TOOL_NAME = "market.read"
_MODES = ("view", "manifest", "full", "describe")
_SCENARIO_TOOL = "market_scenario"
_SCENARIO_URL_ENV = "MARKET_SCENARIO_URL"
_SCENARIO_ENABLED_ENV = "MARKET_SCENARIO_ENABLED"
_SCENARIO_MAX_RESPONSE = 16 * 1024
_SCENARIO_PRICE = re.compile(r"[0-9]{1,12}(?:\.[0-9]{1,12})?")
_SCENARIO_PILOT = {
    "operation": "ofi_exceedance",
    "symbol": "SOLUSDT",
    "venue": "futures",
    "horizon": "15m",
    "interval_seconds": 10,
    "fit_window_minutes": 20,
    "distribution_lookback_minutes": 20,
}


def _load_schemas() -> list[dict[str, Any]]:
    with _SCHEMAS_PATH.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        raise RuntimeError(f"{_SCHEMAS_PATH} carries no tools")
    return tools


def _load_scenario_schemas() -> list[dict[str, Any]]:
    with _SCENARIO_SCHEMAS_PATH.open(encoding="utf-8") as handle:
        payload = json.load(handle)
    tools = payload.get("tools")
    if not isinstance(tools, list) or not tools:
        raise RuntimeError(f"{_SCENARIO_SCHEMAS_PATH} carries no tools")
    return tools


def _scenario_enabled() -> bool:
    return os.environ.get(_SCENARIO_ENABLED_ENV, "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _scenario_error(code: str, details: dict[str, Any] | None = None) -> str:
    return json.dumps({
        "tool": _SCENARIO_TOOL, "schema_version": 1, "status": "error",
        "reason": {"code": code, "details": details or {}}, "result": None,
    }, allow_nan=False)


def _normalize_scenario_args(args: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    allowed = {"operation", "symbol", "venue", "target_price", "horizon"}
    if not isinstance(args, dict) or set(args) - allowed:
        return None, "unknown_scenario_argument"
    if args.get("operation") != _SCENARIO_PILOT["operation"]:
        return None, "unsupported_operation"
    symbol = args.get("symbol")
    venue = args.get("venue")
    if not isinstance(symbol, str) or symbol.strip().upper() != _SCENARIO_PILOT["symbol"]:
        return None, "symbol_not_captured"
    if not isinstance(venue, str) or venue.strip().lower() != _SCENARIO_PILOT["venue"]:
        return None, "symbol_not_captured"
    if args.get("horizon") != _SCENARIO_PILOT["horizon"]:
        return None, "unsupported_horizon"
    target = args.get("target_price")
    if not isinstance(target, str) or len(target) > 26 or _SCENARIO_PRICE.fullmatch(target) is None:
        return None, "invalid_price"
    try:
        normalized = Decimal(target)
    except InvalidOperation:
        return None, "invalid_price"
    if not normalized.is_finite() or normalized <= 0:
        return None, "invalid_price"
    price_text = format(normalized, "f")
    if "." in price_text:
        price_text = price_text.rstrip("0").rstrip(".")
    return {
        "schema_version": 1,
        "operation": _SCENARIO_PILOT["operation"],
        "symbol": _SCENARIO_PILOT["symbol"],
        "venue": _SCENARIO_PILOT["venue"],
        "target_price": price_text,
        "horizon": _SCENARIO_PILOT["horizon"],
        "interval_seconds": _SCENARIO_PILOT["interval_seconds"],
        "fit_window_minutes": _SCENARIO_PILOT["fit_window_minutes"],
        "distribution_lookback_minutes": _SCENARIO_PILOT["distribution_lookback_minutes"],
    }, None


def _call_scenario(request: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    import http.client
    import time
    from contextlib import closing
    from urllib.parse import urlsplit

    base = (os.environ.get(_SCENARIO_URL_ENV) or "").strip().rstrip("/")
    if not base:
        return None, "scenario_service_unconfigured"
    url = urlsplit(base)
    if (url.scheme != "http" or not url.hostname or url.port is None
            or url.username is not None or url.password is not None
            or url.path not in ("", "/") or url.query or url.fragment):
        return None, "scenario_service_unconfigured"
    body = json.dumps(request, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("ascii")
    try:
        timeout = float(os.environ.get("MARKET_SCENARIO_TIMEOUT_S", "20"))
        if not 0 < timeout <= 120:
            timeout = 20.0
    except ValueError:
        timeout = 20.0
    try:
        with closing(http.client.HTTPConnection(url.hostname, url.port, timeout=timeout)) as conn:
            conn.request(
                "POST", "/v1/market/calculate", body,
                {"Content-Type": "application/json", "Accept": "application/json"},
            )
            response = conn.getresponse()
            raw = response.read(_SCENARIO_MAX_RESPONSE + 1)
            status = response.status
    except (OSError, http.client.HTTPException):
        return None, "scenario_service_unavailable"
    if len(raw) > _SCENARIO_MAX_RESPONSE:
        return None, "response_too_large"
    try:
        reply = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, "invalid_response"
    if not isinstance(reply, dict):
        return None, "invalid_response"
    if status != 200:
        reason = reply.get("reason") if isinstance(reply.get("reason"), dict) else {}
        code = reason.get("code")
        if not isinstance(code, str) or not code:
            error = reply.get("error")
            if isinstance(error, dict) and isinstance(error.get("code"), str):
                code = error["code"]
        return None, code if isinstance(code, str) and code else f"http_{status}"
    return reply, None


def _validate_scenario_response(
    reply: dict[str, Any], request: dict[str, Any],
) -> tuple[str | None, dict[str, Any] | None]:
    required = {
        "schema_version", "operation", "method_version", "policy_version", "request",
        "status", "reason", "snapshot", "coverage", "sources", "result",
    }
    if set(reply) != required or reply.get("schema_version") != 1:
        return "invalid_response", None
    if reply.get("operation") != request["operation"] or reply.get("request") != request:
        return "response_identity_mismatch", None
    if not isinstance(reply.get("method_version"), str) or not isinstance(reply.get("policy_version"), str):
        return "invalid_response", None
    if not isinstance(reply.get("snapshot"), dict) or not isinstance(reply.get("coverage"), dict):
        return "invalid_response", None
    if not isinstance(reply.get("sources"), list):
        return "invalid_response", None
    status = reply.get("status")
    reason = reply.get("reason")
    result = reply.get("result")
    if status == "ok":
        if not isinstance(result, dict) or reason is not None:
            return "invalid_response", None
        expires = result.get("expires_at_ms")
        as_of = reply["snapshot"].get("as_of_ms")
        if type(expires) is not int or type(as_of) is not int:
            return "invalid_response", None
    elif status in ("insufficient", "refused", "error"):
        if result is not None or not isinstance(reason, dict) or not isinstance(reason.get("code"), str):
            return "invalid_response", None
    else:
        return "invalid_response", None
    reply = dict(reply)
    reply["tool"] = _SCENARIO_TOOL
    if status == "ok":
        import time

        now_ms = time.time_ns() // 1_000_000
        expired = reply["result"]["expires_at_ms"] < now_ms
        reply["delivery"] = {
            "checked_at_ms": now_ms,
            "expired": expired,
            "label": "historical" if expired else "current_at_delivery",
        }
        reply["historical"] = expired
    return None, reply


def _scenario_handler(args: dict[str, Any] | None = None, **_extra: Any) -> str:
    if not isinstance(args, dict):
        return _scenario_error("invalid_request")
    request, error = _normalize_scenario_args(args)
    if error is not None or request is None:
        return _scenario_error(error or "invalid_request")
    reply, error = _call_scenario(request)
    if error is not None or reply is None:
        return _scenario_error(error or "invalid_response")
    error, validated = _validate_scenario_response(reply, request)
    if error is not None or validated is None:
        return _scenario_error(error or "invalid_response")
    return json.dumps(validated, allow_nan=False, separators=(",", ":"))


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
    if _scenario_enabled():
        for spec in _load_scenario_schemas():
            ctx.register_tool(
                name=spec.get("exposed") or spec["name"].replace(".", "_"),
                toolset=_TOOLSET,
                schema={
                    "description": spec["description"],
                    "parameters": spec["parameters"],
                },
                handler=_scenario_handler,
                description=spec["description"],
                is_async=False,
                emoji="🧮",
                requires_env=[_SCENARIO_ENABLED_ENV],
            )


__all__ = ["call_probe", "register"]
