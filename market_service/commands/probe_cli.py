"""Direct front door for the interpretation probe.

Same functions as the HTTP server, with no socket in between — for tests and
for an operator who wants one envelope on stdout while debugging.

    python -m market_service.commands.probe_cli read --namespace substrate.tape \
        --symbol SOLUSDT
    python -m market_service.commands.probe_cli read --namespace substrate \
        --substrate tape --symbol SOLUSDT --count 5
    python -m market_service.commands.probe_cli list

Exit codes: 0 ok/empty, 1 error, 2 refused.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from market_service.runtime import probe


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only probe: the runtime's declared read surface.",
    )
    short = tuple(name.split(".", 1)[1] for name in probe.TOOL_NAMES)
    parser.add_argument("tool", nargs="?",
                        choices=(*probe.TOOL_NAMES, *short, "list"),
                        help="tool to run (canonical `ns.read` or short "
                             "`read`), or `list` for the names")
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--venue", default=None)
    parser.add_argument("--namespace", default=None,
                        help="a readable namespace id")
    parser.add_argument("--series", default=None,
                        help="deprecated alias for --namespace (a durable series)")
    parser.add_argument("--substrate", default=None,
                        help="required when namespace=substrate (the worker name)")
    parser.add_argument("--count", type=int, default=None,
                        help="page size for streams/rows/lists/manifest children (default 5, max 50)")
    parser.add_argument("--limit", type=int, default=None,
                        help="deprecated alias for --count")
    parser.add_argument("--offset", type=int, default=None,
                        help="skip this many entries/rows/children/items")
    parser.add_argument("--path", default=None,
                        help="canonical path into the payload (from mode=manifest)")
    parser.add_argument("--fields", nargs="+", default=None,
                        help="canonical paths to select together in one view read")
    parser.add_argument("--cursor", default=None,
                        help="opaque stream-entry cursor from a previous page")
    parser.add_argument("--mode", default=None,
                        choices=("view", "manifest", "full", "describe"),
                        help="view (bounded default), manifest (path index), "
                             "full (namespace-root raw) or describe (static metadata)")
    return parser


def _params(args: argparse.Namespace) -> dict[str, object]:
    params: dict[str, object] = {}
    if args.series and not args.namespace:
        args.namespace = args.series
    if args.count is None and args.limit is not None:
        args.count = args.limit
    for key in ("symbol", "venue", "namespace", "substrate", "count",
                "offset", "path", "fields", "cursor", "mode"):
        value = getattr(args, key, None)
        if value is not None:
            params[key] = value
    return params


def _canonical_tool(name: str) -> str:
    if name in probe.TOOL_NAMES:
        return name
    for tool in probe.TOOL_NAMES:
        if tool.rsplit(".", 1)[-1] == name:
            return tool
    return name


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.tool in (None, "list"):
        print(json.dumps({"tools": list(probe.TOOL_NAMES)}, indent=2))
        return 0

    tool = _canonical_tool(args.tool)
    envelope = asyncio.run(probe.dispatch(tool, _params(args)))
    print(json.dumps(envelope, indent=2, default=str))

    status = envelope.get("status")
    if status == "refused":
        return 2
    return 0 if status in ("ok", "empty") else 1


if __name__ == "__main__":
    sys.exit(main())
