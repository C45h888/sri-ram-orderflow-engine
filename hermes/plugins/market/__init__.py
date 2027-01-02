"""Market toolset — bounded published reads plus typed calculation clients.

``market.read`` (exposed ``market_read``) reads ONE published namespace
through the probe's deepened ``/tool/ns.read`` reader: ``view`` (bounded
scalar view), ``manifest`` (canonical child paths), ``full`` (raw namespace
root) or ``describe``. ``market_scenario`` and ``market_diagnostics`` are
thin, separately gated clients of the same read-only calculation service;
their schemas are generated from the market-service contract owner.

Stdlib-only: runs inside Hermes' Python venv; holds no Redis or Postgres
credentials and reaches only the configured probe/scenario URLs.
"""

from __future__ import annotations

import json
import math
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
_SCENARIO_URL_ENV = "MARKET_SCENARIO_URL"
_SCENARIO_MAX_RESPONSE = 16 * 1024
_JSON_TYPES = {str: "string", int: "integer", bool: "boolean",
               dict: "object", list: "array", type(None): "null"}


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


def _flag_enabled(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _scenario_error(spec: dict[str, Any], code: str) -> str:
    return json.dumps({
        "tool": spec["exposed"], "schema_version": spec["wire_version"], "status": "error",
        "reason": {"code": code, "details": {}}, "result": None,
    }, allow_nan=False)


def _normalize_typed_args(
    spec: dict[str, Any], args: dict[str, Any],
) -> tuple[dict[str, Any] | None, str | None]:
    properties = spec["parameters"]["properties"]
    if args.keys() - properties.keys():
        return None, "unknown_scenario_argument"
    operation = args.get("operation")
    if not isinstance(operation, str) or operation not in properties["operation"]["enum"]:
        return None, "unsupported_operation"
    fixed = spec["arguments"].get(operation)
    if not isinstance(fixed, dict):
        return None, "unsupported_operation"
    request = {
        "schema_version": spec["wire_version"],
        "operation": operation,
        **fixed,
    }
    for name in ("symbol", "venue"):
        value = args.get(name)
        if not isinstance(value, str):
            return None, "symbol_not_captured"
        scope_value = next((option for option in properties[name]["enum"]
                            if option.casefold() == value.strip().casefold()), None)
        if scope_value is None:
            return None, "symbol_not_captured"
        request[name] = scope_value
    if "horizon" in properties:
        horizon = args.get("horizon")
        if horizon not in properties["horizon"]["enum"] or horizon != fixed.get("horizon"):
            return None, "unsupported_horizon"
    if "target_price" in properties:
        price = _normalize_price(args.get("target_price"), properties["target_price"]["pattern"])
        if price is None:
            return None, "invalid_price"
        request["target_price"] = price
    if operation == "terminal_threshold":
        thresholds = args.get("thresholds")
        if (not isinstance(thresholds, list) or not 1 <= len(thresholds) <= 8
                or any(
                    not isinstance(item, dict) or set(item) != {"price", "comparison"}
                    or not isinstance(item["price"], str)
                    or item["comparison"] not in ("gte", "lte")
                    for item in thresholds
                )):
            return None, "invalid_thresholds"
        request["thresholds"] = [
            {"price": item["price"], "comparison": item["comparison"]} for item in thresholds
        ]
    elif "thresholds" in args:
        return None, "unknown_scenario_argument"
    return request, None


def _normalize_price(value: Any, pattern: str) -> str | None:
    if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
        return None
    try:
        price = Decimal(value)
    except InvalidOperation:
        return None
    if not price.is_finite() or price <= 0:
        return None
    text = format(price, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate response key")
        result[key] = value
    return result


def _finite_json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("non-finite response number")
    return number


def _call_scenario(request: dict[str, Any]) -> tuple[dict[str, Any] | None, str | None]:
    import http.client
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
        reply = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_json_object,
                           parse_float=_finite_json_float, parse_constant=_finite_json_float)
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


def _validate_typed_response(
    reply: dict[str, Any], request: dict[str, Any], *,
    tool: str, result_fields: dict[str, list[str]],
) -> tuple[str | None, dict[str, Any] | None]:
    required = {
        "schema_version", "operation", "method_version", "policy_version", "request",
        "status", "reason", "snapshot", "coverage", "sources", "result",
    }
    version = reply.get("schema_version")
    if set(reply) != required or type(version) is not int or version != request["schema_version"]:
        return "invalid_response", None
    echo = reply.get("request")
    if (reply.get("operation") != request["operation"] or not isinstance(echo, dict)
            or echo != request or any(type(echo[key]) is not type(value)
                                      for key, value in request.items())):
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
    expiry_required = "expires_at_ms" in result_fields
    if status == "ok":
        if not isinstance(result, dict) or reason is not None:
            return "invalid_response", None
        if (result.keys() != result_fields.keys()
                or any(_JSON_TYPES.get(type(result[key])) not in allowed
                       for key, allowed in result_fields.items())):
            return "invalid_response", None
        if expiry_required and type(reply["snapshot"].get("as_of_ms")) is not int:
            return "invalid_response", None
    elif status in ("insufficient", "refused", "error"):
        if result is not None or not isinstance(reason, dict) or not isinstance(reason.get("code"), str):
            return "invalid_response", None
    else:
        return "invalid_response", None
    reply = dict(reply)
    reply["tool"] = tool
    if status == "ok" and expiry_required:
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


def _typed_handler(spec: dict[str, Any]) -> Callable[..., str]:
    """Bind the registered schema to request construction and reply validation."""
    def handle(args: dict[str, Any] | None = None, **_extra: Any) -> str:
        if not isinstance(args, dict):
            return _scenario_error(spec, "invalid_request")
        request, error = _normalize_typed_args(spec, args)
        if request is None:
            return _scenario_error(spec, error or "invalid_request")
        result_fields = spec["result_fields"].get(request["operation"])
        if not result_fields:
            return _scenario_error(spec, "unsupported_operation")
        reply, error = _call_scenario(request)
        if reply is None:
            return _scenario_error(spec, error or "invalid_response")
        error, validated = _validate_typed_response(
            reply, request, tool=spec["exposed"], result_fields=result_fields,
        )
        if validated is None:
            return _scenario_error(spec, error or "invalid_response")
        return json.dumps(validated, allow_nan=False, separators=(",", ":"))

    return handle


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
    for spec in _load_scenario_schemas():
        flag = spec["enabled_by"]
        if not _flag_enabled(flag):
            continue
        ctx.register_tool(
            name=spec["exposed"],
            toolset=_TOOLSET,
            schema={
                "description": spec["description"],
                "parameters": spec["parameters"],
            },
            handler=_typed_handler(spec),
            description=spec["description"],
            is_async=False,
            emoji="🧮",
            requires_env=[flag],
        )


__all__ = ["call_probe", "register"]
