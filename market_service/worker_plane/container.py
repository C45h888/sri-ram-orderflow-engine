"""Shared HTTP control-plane scaffold for the two worker planes."""

from __future__ import annotations

import logging
import os
from typing import Any

from aiohttp import web

from market_service.worker_plane.healthcheck import check_workers

log = logging.getLogger(__name__)


def settings_from_env() -> dict[str, Any]:
    return {
        "redis_url": os.getenv("REDIS_URL") or "redis://market_writer@localhost:6379/0",
        "prefix": os.getenv("REDIS_KEY_PREFIX") or "marketflow",
        "maxlen": int(os.getenv("REDIS_STREAM_MAXLEN") or 10_000),
    }


async def workers_healthy(store: Any, workers: list[Any]) -> bool:
    return not await check_workers(store, workers)


class WorkerHttpApp:
    """Common endpoints and validation for a plane's worker HTTP app.

    Subclasses supply the plane name, request field/label, registry, governor
    builder, and the two plane-specific pieces: status projection and invoke.
    """

    PLANE = ""
    REQUEST_FIELD = ""
    UNKNOWN_LABEL = ""
    REGISTRY: dict[str, type] = {}
    GOVERNOR_BUILDER = ""

    def __init__(self, store: Any, workers: list[Any]) -> None:
        self.store = store
        self.workers = workers
        self.telemetry = workers[0].telemetry if workers else None
        self.app = web.Application()
        self.app.router.add_get("/health", self._health)
        self.app.router.add_get("/status", self._status)
        self.app.router.add_get("/telemetry", self._telemetry_status)
        self.app.router.add_get("/governance", self._governance)
        self.app.router.add_post("/invoke", self._invoke)
        self.app.router.add_post("/dispatch-ticket", self._dispatch_ticket)

    async def _status_data(self, request: web.Request) -> dict[str, Any]:
        raise NotImplementedError

    async def _invoke(self, request: web.Request) -> web.Response:
        raise NotImplementedError

    async def _governance(self, request: web.Request) -> web.Response:
        plane = self.PLANE
        symbol = request.query.get("symbol", "SOLUSDT").upper()
        substrate = request.query.get("substrate", "").lower()
        latest = await self.store.read(
            "governance.latest",
            ids={"plane": plane, "symbol": symbol, "name": substrate}
            if substrate else {"plane": plane, "symbol": symbol},
        )
        history = await self.store.read(
            "governance.stream", ids={"plane": plane, "symbol": symbol}, count=50)
        denials = await self.store.read(
            "governance.denials", ids={"plane": plane, "symbol": symbol}, count=20)
        alive = await self.store.governance_alive(plane, symbol)
        return web.json_response({
            "plane": plane,
            "symbol": symbol,
            "alive": alive,
            "available": latest is not None,
            "latest": latest,
            "denials": denials,
            "decisions": len(history),
        })

    async def _health(self, request: web.Request) -> web.Response:
        ok = await workers_healthy(self.store, self.workers)
        symbol = request.query.get("symbol", "SOLUSDT").upper()
        return web.json_response(
            {
                "status": "ok" if ok else "degraded",
                "workers": [f"{w.SUBSTRATE_NAME}:{w.symbol}" for w in self.workers],
                "governance": {
                    "plane": self.PLANE,
                    "alive": await self.store.governance_alive(self.PLANE, symbol),
                },
                "telemetry": self.telemetry.health() if self.telemetry else {
                    "status": "unavailable"},
            },
            status=200 if ok else 503,
        )

    async def _status(self, request: web.Request) -> web.Response:
        return web.json_response({
            **(await self._status_data(request)),
            "telemetry": self.telemetry.health() if self.telemetry else {
                "status": "unavailable"},
        })

    async def _telemetry_status(self, _request: web.Request) -> web.Response:
        return web.json_response(
            self.telemetry.health() if self.telemetry else {"status": "unavailable"})

    async def _dispatch_ticket(self, request: web.Request) -> web.Response:
        """Dry-run the dispatch guard: due-check + batch plan, no compute."""
        try:
            body = await request.json()
        except (ValueError, TypeError):
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be a JSON object"}, status=400)
        symbol = str(body.get("symbol") or "").strip().upper()
        if not symbol:
            return web.json_response({"error": "symbol is required"}, status=400)
        names = body.get(self.REQUEST_FIELD)
        if names is not None:
            if not isinstance(names, (list, tuple)):
                return web.json_response(
                    {"error": f"{self.REQUEST_FIELD} must be a list"}, status=400)
            names = [str(n).strip().lower() for n in names if str(n).strip()]
            unknown = [n for n in names if n not in self.REGISTRY]
            if unknown:
                return web.json_response(
                    {"error": f"unknown {self.UNKNOWN_LABEL}: {sorted(unknown)}",
                     "registered": sorted(self.REGISTRY)},
                    status=400,
                )
        try:
            from market_service import governance

            governor = getattr(governance, self.GOVERNOR_BUILDER)(self.store)
            ticket = await governor.authorize_dispatch(
                symbol=symbol, requested=names or None, dry_run=True)
        except Exception as exc:  # noqa: BLE001 — dry-run never 500s on guard build
            log.warning(
                "%s dispatch-ticket guard unavailable (%s); failing open",
                self.PLANE, exc,
            )
            return web.json_response({
                "symbol": symbol, "plane": self.PLANE,
                "allowed": names or sorted(self.REGISTRY),
                "rule": "dispatch-observation-unavailable",
            })
        return web.json_response(ticket.to_dict())
