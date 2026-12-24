"""Calculation-plane supervisor healthcheck facade.

The shared implementation lives in ``worker_plane.healthcheck``; this module
keeps the calculation-plane import path and the legacy human-readable CLI.
"""

from __future__ import annotations

import asyncio
import logging
import os

from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.worker_plane.healthcheck import check_starvation, check_workers
from market_service.worker_plane.runner import runtime_store_from_env

log = logging.getLogger(__name__)


async def run_check() -> int:
    from market_service.substrate_worker.runner import _symbols, build_workers

    store = runtime_store_from_env()
    try:
        workers = build_workers(store, symbols=_symbols())
        missing = await check_workers(store, workers)
        starved = await check_starvation(store, workers)
    finally:
        await store.close()
    if missing:
        print(f"SUBSTRATE UNHEALTHY — missing heartbeats: {sorted(missing)}")
        return 1
    if starved:
        print(f"SUBSTRATE STARVED — live but never fired ({len(starved)}):")
        for entry in sorted(starved)[:12]:
            print(f"  - {entry}")
    print(f"SUBSTRATE HEALTHY — {len(workers)} worker heartbeats present")
    return 0


def main() -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "WARNING"))
    return asyncio.run(run_check())


if __name__ == "__main__":
    raise SystemExit(main())
