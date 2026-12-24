"""Calculation container healthcheck — thin wrapper over the shared probe."""

from __future__ import annotations

import asyncio
import os
import sys

from market_service.worker_plane.healthcheck import run_container_healthcheck


async def _check() -> int:
    from market_service.substrate_worker.runner import _symbols, build_workers

    return await run_container_healthcheck(build_workers, _symbols)


def main() -> int:
    return asyncio.run(_check())


if __name__ == "__main__":
    sys.exit(main())
