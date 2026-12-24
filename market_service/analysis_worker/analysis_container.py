"""Analysis container — the analysis worker plane as ONE service.

Mirror of the calculation container (``substrate_worker.dain_container``):
runs every enabled analysis worker as a long-lived task (each task is the
data-driven ``SubstrateWorkerCore.run_forever`` — blocking XREADGROUP waits,
no timer), with a tiny HTTP control plane on ``ANALYSIS_CONTROL_PORT``
(default 8042): GET /health, GET /status, POST /invoke — the ONLY sanctioned
way for a foreign process (the NOOA container) to request a fire-tick — plus
GET /governance, which reads the analysis governance FSM's decision ledger
(the plane's legality audit trail; docs/PLANE_GOVERNANCE_SPEC.md).
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from typing import Any

from aiohttp import web

from market_service.analysis_worker import ANALYSIS_WORKER_REGISTRY
from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.telemetry_kernel import kernel_for_runtime
from market_service.worker_plane.container import (
    WorkerHttpApp,
    workers_healthy,
)
from market_service.worker_plane.runner import (
    gather_workers,
    log_build_provenance,
    pg_store_from_env,
    pg_strict_from_env,
    runtime_store_from_env,
    stop_workers,
)

log = logging.getLogger(__name__)

DEFAULT_CONTROL_PORT = 8042


async def build_workers(store: RedisRuntimeStore) -> list[Any]:
    from market_service.analysis_worker.runner import (
        _symbols,
        build_workers,
        governance_from_env,
    )

    pg = pg_store_from_env()
    return build_workers(
        store, symbols=_symbols(),
        pg_store=pg, pg_strict=pg_strict_from_env(),
        governor=governance_from_env(store, pg),
        telemetry=kernel_for_runtime(store, pg),
    )


async def health(store: RedisRuntimeStore, workers: list[Any]) -> bool:
    return await workers_healthy(store, workers)


class AnalysisHttpApp(WorkerHttpApp):
    PLANE = "analysis"
    REQUEST_FIELD = "analyses"
    UNKNOWN_LABEL = "analysis worker(s)"
    REGISTRY = ANALYSIS_WORKER_REGISTRY
    GOVERNOR_BUILDER = "build_analysis_governor"

    def __init__(self, store: RedisRuntimeStore, workers: list[Any]) -> None:
        super().__init__(store, workers)

    async def _status_data(self, request: web.Request) -> dict[str, Any]:
        from market_service.analysis_worker.tools import read_state

        return await read_state(self.store, request.query.get("symbol", "SOLUSDT"))

    async def _invoke(self, request: web.Request) -> web.Response:
        """Request one bounded fire-tick per named analysis worker.

        The ONLY sanctioned way for a process outside ``analysis_worker/``
        to fire a worker — same invoke-authority rule as the calc container.
        """
        try:
            body = await request.json()
        except (ValueError, TypeError):
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be a JSON object"}, status=400)
        symbol = str(body.get("symbol") or "").strip().upper()
        if not symbol:
            return web.json_response({"error": "symbol is required"}, status=400)
        analyses = body.get("analyses")
        if analyses is not None:
            if not isinstance(analyses, (list, tuple)):
                return web.json_response({"error": "analyses must be a list"}, status=400)
            analyses = [str(n).strip().lower() for n in analyses if str(n).strip()]
            unknown = [n for n in analyses if n not in ANALYSIS_WORKER_REGISTRY]
            if unknown:
                return web.json_response(
                    {"error": f"unknown analysis worker(s): {sorted(unknown)}",
                     "registered": sorted(ANALYSIS_WORKER_REGISTRY)},
                    status=400)
        try:
            from market_service.governance import build_analysis_governor
            governor = build_analysis_governor(self.store)
            ticket = await governor.authorize_dispatch(
                symbol=symbol, requested=analyses or None)
        except Exception as exc:  # noqa: BLE001 — guard never bricks invokes
            log.warning("analysis dispatch guard unavailable (%s); failing open", exc)
            from market_service.analysis_worker.tools import invoke_many
            result = await invoke_many(
                self.store, symbol, analyses or None, telemetry=self.telemetry)
            result["dispatch_ticket"] = {
                "plane": "analysis", "symbol": symbol,
                "rule": "dispatch-observation-unavailable",
            }
            return web.json_response(result)
        if ticket.deferred or not ticket.allowed:
            return web.json_response({
                "symbol": symbol, "results": {},
                "dispatch_ticket": ticket.to_dict(),
            })
        try:
            from market_service.analysis_worker.tools import invoke_many
            result = await invoke_many(
                self.store, symbol, list(ticket.allowed), telemetry=self.telemetry)
        finally:
            try:
                await governor.release_dispatch_lease(symbol=symbol)
            except Exception:
                pass
        result["dispatch_ticket"] = ticket.to_dict()
        return web.json_response(result)


async def run_container() -> int:
    store = runtime_store_from_env()
    workers = await build_workers(store)
    if not workers:
        log.error("no analysis workers selected — nothing to run")
        await store.close()
        return 1
    http = AnalysisHttpApp(store, workers)
    port = int(os.getenv("ANALYSIS_CONTROL_PORT") or DEFAULT_CONTROL_PORT)
    runner = web.AppRunner(http.app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)  # noqa: S104 — compose boundary
    await site.start()
    log_build_provenance("analysis", log)
    log.info("analysis control plane on 0.0.0.0:%s (%d workers)", port, len(workers))
    try:
        return await gather_workers(
            workers, logger=log, crash_message="analysis worker crashed: %r",
        )
    finally:
        await runner.cleanup()
        await stop_workers(workers, log)
        await store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Analysis container")
    parser.add_argument("--once", action="store_true", help="reserved (not used)")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return asyncio.run(run_container())


if __name__ == "__main__":
    raise SystemExit(main())
