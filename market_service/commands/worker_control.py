"""Operator-only calculation control client (run inside `calculation`)."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

from market_service.runtime.scope import DEFAULT_SYMBOL, normalize_symbol
from market_service.substrate_worker import control_client


def _control_url() -> str:
    # Use the scoped listener selected by the calculation service, not the
    # legacy CALC_CONTROL_URL or the service name (which is dual-homed).
    host = (os.getenv("CALC_CONTROL_BIND_HOST") or "").strip() or "calculation-control"
    try:
        port = int(os.getenv("CALC_CONTROL_PORT") or "8041")
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        raise ValueError("CALC_CONTROL_PORT must be a port from 1 to 65535") from None
    return f"http://{host}:{port}"


def _default_symbol() -> str:
    for symbol in (os.getenv("SUBSTRATE_SYMBOLS") or "").split(","):
        if symbol.strip():
            return symbol
    return os.getenv("MICROSTRUCTURE_SYMBOL") or DEFAULT_SYMBOL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Request a resident calculation worker cycle")
    subcommands = parser.add_subparsers(dest="command", required=True)
    invoke = subcommands.add_parser("invoke", help="request one cycle per selected worker")
    invoke.add_argument("symbol", nargs="?", help="symbol (default: first configured symbol)")
    invoke.add_argument("substrates", nargs="*", help="workers (default: all enabled for symbol)")
    args = parser.parse_args(argv)

    try:
        symbol = normalize_symbol(args.symbol if args.symbol is not None else _default_symbol())
        report = asyncio.run(control_client.request_invoke(
            symbol, args.substrates or None, base_url=_control_url(),
        ))
    except (control_client.CalcPlaneError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
