"""Analysis-plane read/invoke tools — the ``market.read`` discipline, mirrored.

``read_state`` — snapshot (compact-by-default) or single-analysis read;
``invoke_many`` — one bounded fire-tick per named worker (same deterministic
code path the container's POST /invoke uses; run in-process via the CLI).
"""

from __future__ import annotations

from typing import Any

from market_service.analysis_worker import ANALYSIS_WORKER_REGISTRY
from market_service.runtime.read_paths import read_analysis_latest, read_analysis_snapshot
from market_service.worker_plane.tools import project_entry, read_projected_state


async def read_state(
    store: Any,
    symbol: str,
    *,
    analyses: list[str] | tuple[str, ...] | None = None,
    mode: str = "compact",
) -> dict[str, Any]:
    """Read analysis state — snapshot (default) or single analysis."""
    return await read_projected_state(
        store, symbol,
        names=analyses,
        collection_key="analyses",
        latest_reader=read_analysis_latest,
        snapshot_reader=read_analysis_snapshot,
        mode=mode,
    )


async def invoke_one(
    store: Any, symbol: str, analysis: str, *, telemetry: Any | None = None,
) -> dict[str, Any]:
    """One bounded fire-tick for one (analysis, symbol) — in-process."""
    from market_service.substrate_worker.core import SubstrateWorkerCore

    name = analysis.strip().lower()
    worker_cls = ANALYSIS_WORKER_REGISTRY.get(name)
    if worker_cls is None:
        raise ValueError(f"unknown analysis worker {name!r}")
    worker = worker_cls(store, symbol=symbol.upper(), telemetry=telemetry)

    await worker.start()
    try:
        await worker._tick(_now_ms_safe())
        rows = await worker._read_once(block_ms=10)
        await worker._handle_rows(rows, _now_ms_safe())
        return {"analysis": name, "symbol": symbol.upper(),
                "fired": worker.fired_count}
    finally:
        await worker.stop()


def _now_ms_safe() -> int:
    import time
    return int(time.time() * 1000)


_project = project_entry


async def invoke_many(
    store: Any,
    symbol: str,
    analyses: list[str] | tuple[str, ...] | None = None,
    *,
    telemetry: Any | None = None,
) -> dict[str, Any]:
    """One bounded fire-tick per named analysis worker (or all).

    Batched parallel with intra-plane semaphore (analysis = 2). Unknown
    names are errors; result keys stay lower-cased worker names.
    """
    import asyncio as _asyncio

    symbol = symbol.upper()
    names = list(analyses) if analyses else sorted(ANALYSIS_WORKER_REGISTRY)
    import os as _os
    sem = _asyncio.Semaphore(max(1, int(_os.getenv("ANALYSIS_INVOKE_CONCURRENCY", "1"))))
    out: dict[str, Any] = {}

    async def _one(name: str) -> tuple[str, dict[str, Any]]:
        key = name.lower()
        if key not in ANALYSIS_WORKER_REGISTRY:
            return name, {"error": "unknown analysis worker"}
        async with sem:
            return key, await invoke_one(store, symbol, name, telemetry=telemetry)

    for key, result in await _asyncio.gather(*(_one(n) for n in names)):
        out[key] = result
    return {"symbol": symbol, "results": out}
