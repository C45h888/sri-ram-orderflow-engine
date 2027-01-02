"""Read-only operator inventory and telemetry, store-independent reads.

    python -m market_service.commands.operator_inspect namespaces
    python -m market_service.commands.operator_inspect telemetry status
    python -m market_service.commands.operator_inspect telemetry read \
        --plane ingestion --owner poller --subject-id SOLUSDT

Dependency health and published data reads use the existing ``health`` and
``probe_cli`` modules respectively. Telemetry uses the configured runtime
stores (including DATABASE_URL). No purge or projection rebuild is exposed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict
from typing import Any


def _namespaces() -> dict[str, Any]:
    from market_service.runtime.redis_store import NAMESPACES

    return {"namespaces": {name: asdict(spec) for name, spec in sorted(NAMESPACES.items())}}


def _nonblank(value: str) -> str:
    value = value.strip()
    if not value:
        raise argparse.ArgumentTypeError("must not be blank")
    return value


def _telemetry(args: argparse.Namespace) -> tuple[dict[str, Any], bool]:
    from market_service.commands import telemetry

    if args.action == "status":
        result = asyncio.run(telemetry.telemetry_status())
        failed = any(
            row is not None and row.get("available") is False and "error" in row
            for row in result["health"].values()
        )
    else:
        result = asyncio.run(telemetry.telemetry_read(
            plane=args.plane, owner=args.owner.lower(), subject_type=args.subject_type.lower(),
            subject_id=args.subject_id, limit=args.limit, rebuild=False,
        ))
        failed = result["source"] not in ("postgres", "redis")
    return result, result["available"] and not failed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect configured Redis namespaces or read bounded runtime telemetry.",
        epilog="Exit codes: 0 data available, 1 unavailable/read failure, 2 invalid arguments.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("namespaces", help="list the static Redis namespace registry")
    telemetry = commands.add_parser("telemetry", help="read governed runtime telemetry")
    reads = telemetry.add_subparsers(dest="action", required=True)
    reads.add_parser("status", help="read sink health and the projection cursor")
    read = reads.add_parser(
        "read", help="read one subject's events and projection", allow_abbrev=False,
    )
    read.add_argument("--plane", required=True,
                      choices=("ingestion", "capture", "calculation", "analysis", "agentic"))
    read.add_argument("--owner", required=True, type=_nonblank, help="telemetry emitter")
    read.add_argument("--subject-type", default="symbol", type=_nonblank)
    read.add_argument("--subject-id", required=True, type=_nonblank)
    read.add_argument("--limit", type=int, default=50,
                      help="event count (default: 50, clamped to the telemetry reader's cap)")
    args = parser.parse_args(argv)

    try:
        if args.command == "namespaces":
            result, ok = _namespaces(), True
        else:
            result, ok = _telemetry(args)
    except Exception as exc:
        action = f"telemetry {args.action}" if args.command == "telemetry" else args.command
        result, ok = {
            "action": action, "status": "error", "error": f"{action} failed ({type(exc).__name__})",
        }, False
    print(json.dumps(result, indent=2, default=str))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
