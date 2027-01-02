"""Isolated read-only market calculation service (Phase 3-2).

It hosts the typed OFI pilot, opt-in tape diagnostics and the trusted wall
calculation. The service has reader-only store credentials, no published
port, and no writer/worker control path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import time
from typing import Any

from aiohttp import web

from market_service.market_calculation.contracts import (
    MAX_REQUEST_BYTES, InvalidRequest, parse_request, validation_error,
)
from market_service.market_calculation.live_tools import (
    DIAGNOSTIC_ARGUMENTS, FORWARD_ARGUMENTS, PILOT_OPERATION,
)
from market_service.market_calculation.registry import OPERATIONS, input_problem
from market_service.market_calculation.wall import analyze as analyze_wall
from market_service.runtime.scenario_inputs import (
    LiveScenarioEvaluator, create_evaluator_from_env,
)

log = logging.getLogger("market_scenarios")

WALL_MAX_REQUEST_BYTES = int(os.environ.get("SCENARIO_WALL_MAX_REQUEST_BYTES", str(16 * 1024)))
WALL_MAX_RESPONSE_BYTES = int(os.environ.get("SCENARIO_WALL_MAX_RESPONSE_BYTES", str(8 * 1024)))
# Chosen from the measured live distribution (60 sequential calls: ok p50
# 1.80 s, p95 2.80 s, max 3.59 s; one completion-phase outlier overran the
# previous 5.0 s bound and failed closed with HTTP 503). This is a per-request
# budget, not a queue or concurrency gate, and stays configurable.
DEFAULT_REQUEST_DEADLINE_S = 8.0
DEFAULT_PORT = 8070
_EVALUATOR_KEY = web.AppKey("evaluator", LiveScenarioEvaluator)


def _typed_error(
    operation: str | None, code: str, *, status: str = "error", **details: Any,
) -> dict[str, Any]:
    spec = OPERATIONS.get(operation or "")
    return {
        "schema_version": 1,
        "operation": operation,
        "method_version": spec.method_version if spec else None,
        "policy_version": spec.policy_version if spec else None,
        "request": None,
        "status": status,
        "reason": {"code": code, "details": details},
        "snapshot": {"id": None, "as_of_ms": None, "anchor_update_id": None, "read_at_ms": None},
        "coverage": {"live_eligible": False, "continuity": "not_attested"},
        "sources": [],
        "result": None,
    }


def _json_response(payload: dict[str, Any], *, status: int = 200) -> web.Response:
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    return web.Response(
        body=body, status=status, content_type="application/json",
        headers={"Cache-Control": "no-store"},
    )


def _enabled(name: str = "SCENARIO_SERVICE_ENABLED") -> bool:
    return os.environ.get(name, "false").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _request_deadline_s() -> float:
    """Bounded per-request server deadline (not a queue/concurrency gate)."""
    raw = os.environ.get("SCENARIO_REQUEST_DEADLINE_S", str(DEFAULT_REQUEST_DEADLINE_S))
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_REQUEST_DEADLINE_S
    if not 0 < value <= 120:
        return DEFAULT_REQUEST_DEADLINE_S
    return value


async def _health(request: web.Request) -> web.Response:
    if not _enabled():
        return _json_response({"status": "disabled", "service": "market-scenarios"}, status=503)
    operations = [PILOT_OPERATION]
    if _enabled("SCENARIO_DIAGNOSTICS_ENABLED"):
        operations.extend(DIAGNOSTIC_ARGUMENTS)
    if _enabled("SCENARIO_FORWARD_ENABLED"):
        operations.extend(FORWARD_ARGUMENTS)
    return _json_response({
        "status": "ok", "service": "market-scenarios",
        "operations": operations, "routes": ["/v1/market/calculate", "/v1/market/wall"],
    })


async def _calculate(request: web.Request) -> web.Response:
    if not _enabled():
        return _json_response(_typed_error(None, "service_disabled"), status=503)
    if request.content_type != "application/json":
        return _json_response(validation_error(InvalidRequest("invalid_content_type", "content_type")), status=400)
    try:
        body = await request.read()
    except web.HTTPRequestEntityTooLarge:
        return _json_response(
            validation_error(InvalidRequest("invalid_request_size", "request")), status=413,
        )
    except Exception:
        return _json_response(_typed_error(None, "request_unreadable"), status=400)
    if len(body) > MAX_REQUEST_BYTES:
        return _json_response(
            validation_error(InvalidRequest("invalid_request_size", "request")), status=413,
        )
    try:
        typed = parse_request(body)
    except InvalidRequest as exc:
        return _json_response(validation_error(exc), status=413 if exc.code == "invalid_request_size" else 400)
    if typed.operation in DIAGNOSTIC_ARGUMENTS:
        if not _enabled("SCENARIO_DIAGNOSTICS_ENABLED"):
            return _json_response(input_problem(typed, "refused", "operation_not_enabled").to_dict())
    elif typed.operation in FORWARD_ARGUMENTS:
        if not _enabled("SCENARIO_FORWARD_ENABLED"):
            return _json_response(input_problem(typed, "refused", "operation_not_enabled").to_dict())
    elif typed.operation != PILOT_OPERATION:
        # A registered operation this route does not admit is a domain refusal,
        # not a validation error: parse_request already rejected unknown
        # operations with HTTP 400. The model must receive a typed disposition
        # with its request echoed, never an opaque transport error.
        return _json_response(
            input_problem(typed, "refused", "operation_not_enabled").to_dict(),
        )
    evaluator: LiveScenarioEvaluator | None = request.app.get(_EVALUATOR_KEY)
    if evaluator is None:
        return _json_response(_typed_error(typed.operation, "service_disabled"), status=503)
    deadline_s = _request_deadline_s()
    started = time.monotonic()
    phase = "acquisition"
    try:
        async with asyncio.timeout(deadline_s):
            envelope = await evaluator.evaluate_live(typed)
            phase = "completion"
            if time.monotonic() - started >= deadline_s:
                raise TimeoutError
            raw = envelope.to_bytes()
    except TimeoutError:
        log.warning(
            "scenario request cancelled operation=%s phase=%s reason=deadline_exceeded",
            typed.operation, phase,
        )
        return _json_response(
            _typed_error(typed.operation, "deadline_exceeded"), status=503,
        )
    except asyncio.CancelledError:
        log.warning(
            "scenario request cancelled operation=%s phase=%s reason=client_disconnected",
            typed.operation, phase,
        )
        raise
    except Exception as exc:  # noqa: BLE001 — never leak source errors or credentials
        log.warning("calculation failed: %s", type(exc).__name__)
        return _json_response(_typed_error(typed.operation, "calculation_failed"), status=500)
    payload = json.loads(raw.decode("ascii"))
    if payload["status"] == "error":
        return _json_response(payload, status=503 if payload["reason"]["code"] == "deadline_exceeded" else 500)
    return _json_response(payload)


async def _wall(request: web.Request) -> web.Response:
    if not _enabled():
        return _json_response({"status": "error", "reason": "service_disabled"}, status=503)
    if request.content_type != "application/json":
        return _json_response({"status": "error", "reason": "invalid_content_type"}, status=400)
    try:
        body = await request.read()
    except web.HTTPRequestEntityTooLarge:
        return _json_response(
            {"status": "error", "reason": "wall_analysis request exceeds configured limit"},
            status=413,
        )
    except Exception:
        return _json_response({"status": "error", "reason": "request_unreadable"}, status=400)
    if len(body) > WALL_MAX_REQUEST_BYTES:
        return _json_response(
            {"status": "error", "reason": "wall_analysis request exceeds configured limit"},
            status=413,
        )
    try:
        req = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _json_response({"status": "error", "reason": "Expected a finite JSON wall analysis request."}, status=400)
    reply = analyze_wall(req)
    encoded = json.dumps(reply, allow_nan=False, separators=(",", ":")).encode("ascii")
    if len(encoded) > WALL_MAX_RESPONSE_BYTES:
        return _json_response(
            {"status": "error", "reason": "wall_analysis result exceeds configured limit"},
            status=500,
        )
    return _json_response(reply)


async def _cleanup(app: web.Application) -> None:
    evaluator = app.get(_EVALUATOR_KEY)
    if evaluator is not None:
        await evaluator.redis.aclose()
        await evaluator.postgres.close()


def create_app(evaluator: LiveScenarioEvaluator | None = None) -> web.Application:
    app = web.Application(
        client_max_size=max(MAX_REQUEST_BYTES, WALL_MAX_REQUEST_BYTES) + 1024,
    )
    app[_EVALUATOR_KEY] = evaluator
    app.router.add_get("/health", _health)
    app.router.add_post("/v1/market/calculate", _calculate)
    app.router.add_post("/v1/market/wall", _wall)
    app.on_cleanup.append(_cleanup)
    return app


def _bind_host() -> str:
    configured = os.environ.get("SCENARIO_BIND_HOST", "").strip() or "0.0.0.0"
    try:
        socket.inet_aton(configured)
        return configured
    except OSError:
        pass
    try:
        infos = socket.getaddrinfo(configured, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise RuntimeError("scenario bind host alias did not resolve") from exc
    for family, _type, _proto, _canonname, sockaddr in infos:
        if family == socket.AF_INET:
            return str(sockaddr[0])
    raise RuntimeError("scenario bind host has no IPv4 interface")


async def _run() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    if not _enabled():
        log.error("scenario service is disabled; set SCENARIO_SERVICE_ENABLED=true to start it")
        return 1
    try:
        redis, pool, evaluator = await create_evaluator_from_env()
    except Exception as exc:  # noqa: BLE001 — startup logs sanitized errors only
        log.error("scenario service startup refused: %s", type(exc).__name__)
        return 1
    app = create_app(evaluator)
    host = _bind_host()
    port = int(os.environ.get("SCENARIO_SERVICE_PORT", str(DEFAULT_PORT)))
    log.info("market-scenarios listening on %s:%s", host, port)
    runner = web.AppRunner(app, handler_cancellation=True)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
    return 0


def main() -> int:
    return asyncio.run(_run())


if __name__ == "__main__":
    raise SystemExit(main())
