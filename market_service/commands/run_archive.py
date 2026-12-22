"""Read one exact stored legacy run or frozen answer; no rendering or fallback."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import uuid
from typing import Any

from market_service.runtime.capture_scope import capture_scope
from market_service.runtime.postgres_store import PostgresRuntimeStore
from market_service.runtime.scope import Scope


async def read_archive(scope: Scope, run_id: uuid.UUID, *, answer_only: bool) -> dict[str, Any]:
    field = "answer_text" if answer_only else "record"
    result = {"status": "not_found", "source": "postgres", "run_id": str(run_id),
              "scope": scope.to_state(), field: None}
    try:
        store = PostgresRuntimeStore(os.getenv("DATABASE_URL"))
        try:
            async with asyncio.timeout(5):
                row = await store.read_canonical_output(run_id=str(run_id))
        finally:
            await store.close()
    except Exception as exc:
        return {**result, "status": "error", "error": type(exc).__name__}
    # The underlying exact archive read is global by ID. Never display a
    # different scope or substitute the latest run if the inputs disagree.
    if (row is None or str(row.get("run_id")) != str(run_id)
            or (row.get("symbol"), row.get("venue")) != (scope.symbol, scope.venue)):
        return result
    return {**result, "status": "ok", field: row.get("answer_text") if answer_only else row}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("view", choices=("read", "answer"))
    parser.add_argument("symbol")
    parser.add_argument("--venue", required=True)
    parser.add_argument("--run-id", required=True, type=uuid.UUID)
    args = parser.parse_args(argv)
    try:
        scope = capture_scope(args.symbol, args.venue)
    except ValueError as exc:
        parser.error(str(exc))
    result = asyncio.run(read_archive(scope, args.run_id, answer_only=args.view == "answer"))
    print(json.dumps(result, default=str, ensure_ascii=False))
    return {"ok": 0, "error": 1, "not_found": 3}[result["status"]]


if __name__ == "__main__":
    raise SystemExit(main())
