"""Shared supervisor-key healthchecks for both worker planes.

Every worker refreshes its supervisor key once per completed read cycle. A
missing key means that the (worker, symbol) reader task is dead. Both compose
healthchecks and the control-plane ``/health`` endpoints use these helpers.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Callable

from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.worker_plane.runner import runtime_store_from_env

log = logging.getLogger(__name__)


async def check_workers(store: RedisRuntimeStore, workers: list[Any]) -> list[str]:
    """Return ``name:symbol`` pairs whose supervisor key is absent."""
    missing: list[str] = []
    for worker in workers:
        try:
            alive = await store.redis.get(worker._supervisor_key)
        except Exception as exc:  # noqa: BLE001 — healthcheck must never crash
            log.warning("healthcheck read failed for %s: %s", worker._supervisor_key, exc)
            alive = None
        if alive is None:
            missing.append(f"{worker.SUBSTRATE_NAME}:{worker.symbol}")
    return missing


async def check_starvation(store: RedisRuntimeStore, workers: list[Any]) -> list[str]:
    """Return ``name:symbol: reason`` for live-but-starved workers.

    A worker is starved when its heartbeat exists (alive) yet it has never
    fired AND carries a standing read error — the signature of an empty
    upstream (capture down) or a lost consumer group, NOT of a dead task.
    Fresh workers (no error yet) and once-fired workers never flag, so this
    is informational: liveness gates stay on ``check_workers``.
    """
    starved: list[str] = []
    for worker in workers:
        try:
            raw = await store.redis.get(worker._supervisor_key)
        except Exception:  # noqa: BLE001 — healthcheck must never crash
            continue  # absent key is check_workers' domain, not ours
        if raw is None:
            continue
        try:
            beat = json.loads(raw) if isinstance(raw, (str, bytes)) else raw
        except ValueError:
            continue
        if not isinstance(beat, dict):
            continue
        try:
            fired = int(beat.get("fired") or 0)
        except (TypeError, ValueError):
            fired = 0
        err = str(beat.get("last_error") or "").strip()
        if fired == 0 and err:
            starved.append(f"{worker.SUBSTRATE_NAME}:{worker.symbol}: {err[:160]}")
    return starved


async def run_container_healthcheck(
    builder: Callable[[RedisRuntimeStore, list[str]], Any],
    symbols: Callable[[], list[str]],
) -> int:
    """Build the plane's workers and return 0/1 from supervisor liveness."""
    store = runtime_store_from_env()
    try:
        workers = builder(store, symbols=symbols())
        missing = await check_workers(store, workers)
        return 0 if not missing else 1
    finally:
        await store.close()
