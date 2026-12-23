"""Standalone operator commands for REST polling and WS capture inspection.

    python -m market_service.commands.poller_control scope
    python -m market_service.commands.poller_control status
    python -m market_service.commands.poller_control set SOLUSDT,BTCUSDT
    python -m market_service.commands.poller_control reset

Scope is based on the command's environment and Redis, so run it in the
ingest service's environment. An observation is the last stored projection,
not proof of freshness or health. Null means the projection was unavailable;
read failures are listed separately from absent projections. Scope can succeed
before the first projection; status requires both projections. Set and reset
change only the REST override and do not wait for a poll cycle.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from typing import Any


def _pane() -> dict[str, Any]:
    return {"configured": None, "observed": None, "errors": {}}


def _has_symbols(value: Any) -> bool:
    return isinstance(value, (list, tuple)) and bool(value) and all(
        isinstance(symbol, str) and bool(symbol.strip()) for symbol in value
    )


async def _rest_poller() -> dict[str, Any]:
    from market_service.interaction_plane import control, stores
    from market_service.poller import resolve_active_symbols

    pane = _pane()
    try:
        settings = stores.settings_redis()
        # The poller resolver labels equal tuples as `symbols_env`. Report
        # explicit POLL_SYMBOLS provenance even if the two lists are equal.
        fallback_source = (
            "poll_symbols_env"
            if any(part.strip() for part in os.getenv("POLL_SYMBOLS", "").split(","))
            else "symbols_env"
        )
        configured = pane["configured"] = {
            "symbols": None,
            "source": None,
            "poll_seconds": settings.poll_seconds,
            "env_fallback": {"symbols": list(settings.poll_symbols), "source": fallback_source},
        }
        store = stores.open_redis(settings)
        try:
            symbols, source = await resolve_active_symbols(store, settings)
        finally:
            await store.close()
        if _has_symbols(symbols):
            configured.update(
                symbols=list(symbols),
                source=source if source == "redis_control" else fallback_source,
            )
        else:
            pane["errors"]["configured"] = "poller symbol set contains invalid entries"
    except Exception as exc:
        pane["errors"]["configured"] = (
            f"could not resolve REST poller symbols ({type(exc).__name__})"
        )

    try:
        status = await control.poller_status()
        if status["status"] == "ok":
            if not _has_symbols(status.get("symbols")):
                pane["errors"]["observed"] = "poller.status has no valid symbol list"
            else:
                # Keep the producer's observed source and timing, not the wrapper.
                pane["observed"] = {
                    k: v for k, v in status.items() if k not in ("status", "action")
                }
    except Exception as exc:
        pane["errors"]["observed"] = f"could not read poller.status ({type(exc).__name__})"
    return pane


async def _ws_capture() -> dict[str, Any]:
    from market_service.runtime.capture_scope import configured_capture_scope
    from market_service.runtime.redis_store import RedisRuntimeStore

    pane = _pane()
    try:
        scope = configured_capture_scope()
        ids = pane["configured"] = scope.as_scope_dict()
    except ValueError as exc:
        pane["errors"]["configured"] = str(exc)
        return pane

    try:
        # Match MicrostructureSettings' Redis target without validating the
        # unrelated REST Settings (SYMBOLS, POLL_SYMBOLS, etc.).
        store = RedisRuntimeStore(
            os.getenv("REDIS_URL", "redis://market_writer@redis:6379/0"),
            os.getenv("REDIS_KEY_PREFIX", "marketflow"),
        )
        try:
            status = await store.read("micro.status", ids=ids)
        finally:
            await store.close()
        if status is not None:
            if status.get("symbol") != scope.symbol or status.get("venue") != scope.venue:
                pane["errors"]["observed"] = (
                    "micro.status identity does not match configured capture"
                )
            elif not isinstance(status.get("state"), str) or not status["state"].strip():
                pane["errors"]["observed"] = "micro.status has no capture state"
            else:
                pane["observed"] = status
    except Exception as exc:
        pane["errors"]["observed"] = f"could not read micro.status ({type(exc).__name__})"
    return pane


async def _report(action: str) -> dict[str, Any]:
    rest = await _rest_poller()
    ws = await _ws_capture()
    if rest["errors"] or ws["errors"]:
        status = "error"
    elif action == "status" and (rest["observed"] is None or ws["observed"] is None):
        status = "unavailable"
    else:
        status = "ok"
    return {"action": action, "status": status, "rest_poller": rest, "ws_capture": ws}


async def _control(action: str, symbols: list[str]) -> dict[str, Any]:
    from market_service.interaction_plane import control

    result = await (control.poller_set(symbols) if action == "set" else control.poller_reset())
    if result["status"] == "ok":
        result["note"] = (
            "REST override updated; check status for the last cycle. WS capture unchanged."
        )
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect and control REST polling; inspect WS capture.",
        epilog="Exit codes: 0 success, 1 unavailable/operation failure, 2 invalid arguments.",
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("scope", help="show configured scopes and any last observations")
    commands.add_parser("status", help="show both scopes; require both observations")
    set_cmd = commands.add_parser("set", help="write the REST poller's symbol override")
    set_cmd.add_argument("symbols", help="comma-separated symbols")
    commands.add_parser(
        "reset", help="clear the REST override (fall back to POLL_SYMBOLS or SYMBOLS)",
    )
    args = parser.parse_args(argv)

    symbols = args.symbols.split(",") if args.action == "set" else []
    if args.action == "set" and not any(symbol.strip() for symbol in symbols):
        print(json.dumps({
            "action": "set", "status": "error", "error": "no valid symbols provided",
        }))
        return 2

    try:
        if args.action in ("set", "reset"):
            result = asyncio.run(_control(args.action, symbols))
        else:
            result = asyncio.run(_report(args.action))
    except Exception as exc:
        result = {
            "action": args.action, "status": "error",
            "error": f"poller {args.action} failed ({type(exc).__name__})",
        }
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
