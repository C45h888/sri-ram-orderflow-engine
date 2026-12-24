"""Analysis worker runner — process entrypoint for the analysis plane.

Mirrors ``substrate_worker.runner``: instantiates the enabled analysis
workers (env-selected) and runs them as async tasks in ONE process; each
worker keeps its own consumer group and supervisor key on the Redis plane
(analysis keyspace), so per-domain isolation is preserved without
process-per-worker sprawl.

Env:
    ANALYSIS_WORKERS        comma list of analysis names, or "all"
    ANALYSIS_SYMBOLS        comma list of symbols (default MICROSTRUCTURE_SYMBOL
                            or SOLUSDT)
    ANALYSIS_COOLDOWN_S     global probe-cooldown override
    ANALYSIS_STALENESS_S    global staleness override
    DEPTH_LEVELS            canonical order-book depth (default resolver)
    LOG_LEVEL               (default INFO)
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from typing import Any

from market_service.analysis_worker import ANALYSIS_WORKER_REGISTRY
from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.telemetry_kernel import kernel_for_runtime
from market_service.worker_plane import runner as _plane_runner

log = logging.getLogger(__name__)


def _split_env(name: str, default: str) -> list[str]:
    return _plane_runner.split_env(name, default)


def _symbols() -> list[str]:
    return _plane_runner.symbols_from_env("ANALYSIS_SYMBOLS")


def build_workers(
    store: RedisRuntimeStore,
    *,
    symbols: list[str],
    names: list[str] | None = None,
    pg_store: Any | None = None,
    pg_strict: bool = True,
    governor: Any | None = None,
    telemetry: Any | None = None,
) -> list[Any]:
    """Instantiate the enabled analysis workers (registry-driven)."""
    selected = names or _split_env("ANALYSIS_WORKERS", "all")
    if "all" in selected:
        selected = sorted(ANALYSIS_WORKER_REGISTRY)
    cooldown_raw = os.getenv("ANALYSIS_COOLDOWN_S")
    staleness_raw = os.getenv("ANALYSIS_STALENESS_S")
    cooldown_s = int(cooldown_raw) if cooldown_raw else None
    staleness_s = int(staleness_raw) if staleness_raw else None
    workers: list[Any] = []
    for name in selected:
        worker_cls = ANALYSIS_WORKER_REGISTRY.get(name.lower())
        if worker_cls is None:
            raise ValueError(
                f"unknown analysis worker {name!r}; registered: {sorted(ANALYSIS_WORKER_REGISTRY)}"
            )
        for symbol in symbols:
            workers.append(worker_cls(
                store,
                symbol=symbol,
                cooldown_s=cooldown_s,
                staleness_s=staleness_s,
                pg_store=pg_store,
                pg_strict=pg_strict,
                governor=governor,
                telemetry=telemetry,
            ))
    return workers


def governance_from_env(store: RedisRuntimeStore, pg_store: Any | None = None) -> Any | None:
    """The analysis plane's governance governor (default ON).

    ``ANALYSIS_GOVERNANCE=0`` disables the gate. The analysis FSM is the
    plane's sole legality authority: it enforces the substrate-root rule
    (every analysis worker must reduce substrate state), checks the outputs
    in the analysis keyspace, and gates the PG write.
    """
    return _plane_runner.governance_from_env(
        env_var="ANALYSIS_GOVERNANCE",
        builder_name="build_analysis_governor",
        store=store,
        pg_store=pg_store,
    )


async def run_forever() -> int:
    store = _plane_runner.runtime_store_from_env()
    pg = _plane_runner.pg_store_from_env()
    workers: list[Any] = []
    try:
        workers = build_workers(
            store, symbols=_symbols(),
            pg_store=pg, pg_strict=_plane_runner.pg_strict_from_env(),
            governor=governance_from_env(store, pg),
            telemetry=kernel_for_runtime(store, pg),
        )
        if not workers:
            log.error("no analysis workers selected — nothing to run")
            return 1
        log.info(
            "analysis workers starting: %s (symbols=%s)",
            [f"{w.SUBSTRATE_NAME}:{w.symbol}" for w in workers], _symbols(),
        )
        return await _plane_runner.gather_workers(
            workers, logger=log, crash_message="analysis worker crashed: %r",
        )
    finally:
        await _plane_runner.stop_workers(workers, log)
        await store.close()
        await _plane_runner.close_pg_store(pg, log)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    try:
        return asyncio.run(run_forever())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
