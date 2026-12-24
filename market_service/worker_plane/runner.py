"""Shared environment, store, and lifecycle helpers for both worker planes."""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from market_service.runtime.redis_store import RedisRuntimeStore


def split_env(name: str, default: str, *, uppercase: bool = False) -> list[str]:
    raw = os.getenv(name, default).strip()
    values = [part.strip() for part in raw.split(",") if part.strip()]
    return [value.upper() for value in values] if uppercase else [value.lower() for value in values]


def symbols_from_env(var_name: str) -> list[str]:
    explicit = os.getenv(var_name)
    if explicit:
        return [s.strip().upper() for s in explicit.split(",") if s.strip()]
    return [(os.getenv("MICROSTRUCTURE_SYMBOL") or "SOLUSDT").upper()]


def runtime_store_from_env() -> RedisRuntimeStore:
    return RedisRuntimeStore(
        os.getenv("REDIS_URL") or "redis://market_writer@localhost:6379/0",
        os.getenv("REDIS_KEY_PREFIX") or "marketflow",
        int(os.getenv("REDIS_STREAM_MAXLEN") or 10_000),
    )


def pg_store_from_env() -> Any | None:
    """Build the Postgres ledger handle from ``DATABASE_URL`` (None if unset)."""
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        return None
    from market_service.runtime.postgres_store import PostgresRuntimeStore

    return PostgresRuntimeStore(database_url)


def pg_strict_from_env() -> bool:
    """PG strict mode from ``SUBSTRATE_PG_STRICT`` (default on)."""
    return (os.getenv("SUBSTRATE_PG_STRICT") or "1").strip() != "0"


def governance_from_env(
    *,
    env_var: str,
    builder_name: str,
    store: RedisRuntimeStore,
    pg_store: Any | None = None,
) -> Any | None:
    """Build the plane's governor unless its kill switch disables it."""
    if (os.getenv(env_var) or "1").strip() == "0":
        return None
    from market_service import governance

    return getattr(governance, builder_name)(store, pg_store)


def log_build_provenance(plane: str, logger: logging.Logger) -> None:
    """Log the image build provenance baked into the container, if present."""
    provenance = {"GIT_SHA": "unknown", "GIT_DIRTY": "unknown", "BUILD_UTC": "unknown"}
    try:
        with open("/app/BUILD_PROVENANCE", encoding="utf-8") as handle:
            for raw in handle.read().splitlines():
                key, _, value = raw.partition("=")
                if key.strip() in provenance:
                    provenance[key.strip()] = value.strip()
    except OSError:
        pass
    logger.info(
        "provenance plane=%s sha=%s dirty=%s built=%s",
        plane,
        provenance["GIT_SHA"],
        provenance["GIT_DIRTY"],
        provenance["BUILD_UTC"],
    )


async def gather_workers(
    workers: list[Any],
    *,
    logger: logging.Logger,
    crash_message: str = "worker crashed: %r",
) -> int:
    """Run all workers until cancelled; return 0 when none crashed."""
    results = await asyncio.gather(
        *(worker.run_forever() for worker in workers),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, BaseException)]
    for failure in failures:
        logger.error(crash_message, failure)
    return 0 if not failures else 1


async def stop_workers(workers: list[Any], logger: logging.Logger) -> None:
    for worker in workers:
        try:
            await worker.stop()
        except Exception:  # noqa: BLE001 — cleanup must continue
            logger.exception("worker %s stop failed", worker.SUBSTRATE_NAME)


async def close_pg_store(pg_store: Any | None, logger: logging.Logger) -> None:
    if pg_store is None:
        return
    try:
        await pg_store.close()
    except Exception:  # noqa: BLE001 — cleanup must continue
        logger.exception("pg store close failed")
