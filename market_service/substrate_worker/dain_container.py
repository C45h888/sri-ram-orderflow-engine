"""Calculation container — the substrate worker plane as one service.

Runs every enabled substrate worker as a long-lived task (each task is the
data-driven ``SubstrateWorkerCore.run_forever``: blocking XREADGROUP waits,
no timer). An HTTP control plane (``aiohttp``, restricted to the worker
network in Compose) lets callers request a report from a resident worker's
next normal decision cycle and read its state.

Endpoints (port ``CALC_CONTROL_PORT``, default 8041):

  GET  /health     exit-0/1 semantics over HTTP: every selected worker's
                   supervisor heartbeat key must exist.
  GET  /status     per-(worker, symbol) {substrate, symbol, fired, status,
                   age_ms, last_error} from supervisor keys + latest
                   projections (same data as ``--substrate-read``).
  POST /invoke     {"symbol": "SOLUSDT", "substrates": ["tape", ...]} → one
                   resident cycle per allowed worker, preserving its fire
                   gates and durable ledger. Unconfigured symbol or unknown/
                   disabled worker → 400; a worker can decline to fire (200,
                   ``fired: 0``).
  GET  /governance?symbol=&substrate=  the calculation governance FSM's own
                   decision ledger (latest + denials + count) — the plane's
                   legality audit trail (docs/PLANE_GOVERNANCE_SPEC.md).

**This endpoint is the only sanctioned way for a process outside
``market_service/substrate_worker/`` to request a fire-tick.** Worker identity
is ``(substrate, symbol)`` and never the process, so a foreign process that
builds its own ``SubstrateWorkerCore`` would overwrite this container's
supervisor heartbeat (and with it the fire-dedupe high-water state, which
shares that key) and consume raw-stream entries from its consumer group with
``noack=True`` — unrecoverably. Invoking here observes the resident worker's
own decision without creating a worker, scheduling an extra read, or writing
an extra heartbeat.

No timer loops live in this process; wake-condition tuning happens at
real-time test time against the deterministic dispatch order in the core.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import socket
from ipaddress import IPv4Address
from typing import Any

from aiohttp import web

from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.telemetry_kernel import kernel_for_runtime
from market_service.substrate_worker import WORKER_REGISTRY, SubstrateWorkerCore
from market_service.substrate_worker import tools as substrate_tools

log = logging.getLogger(__name__)

DEFAULT_CONTROL_PORT = 8041


def _resolve_bind_address(host: str) -> str:
    # Compose aliases are scoped to one network. Bind the resolved address,
    # not the service name (which can resolve on both networks) or a wildcard.
    try:
        addresses = set(socket.gethostbyname_ex(host)[2])
    except OSError as exc:
        raise RuntimeError(f"cannot resolve listener host {host!r}") from exc
    if len(addresses) != 1:
        raise RuntimeError(f"listener host {host!r} must resolve to one IPv4 address")
    address = IPv4Address(addresses.pop())
    if address.is_unspecified or address.is_multicast or address.is_reserved:
        raise RuntimeError(f"listener host {host!r} must be a specific unicast address")
    return str(address)


def _listener_addresses() -> tuple[str, str | None]:
    """Select separate bind addresses before starting workers or HTTP sites."""
    control = (os.environ.get("CALC_CONTROL_BIND_HOST") or "").strip()
    probe = (os.environ.get("PROBE_BIND_HOST") or "").strip()
    probe_enabled = bool((os.environ.get("PROBE_REDIS_URL") or "").strip())
    if probe_enabled and not (control and probe):
        raise RuntimeError(
            "in-process probe requires CALC_CONTROL_BIND_HOST and PROBE_BIND_HOST"
        )
    control_address = _resolve_bind_address(control) if control else "127.0.0.1"
    probe_address = _resolve_bind_address(probe) if probe_enabled else None
    if control_address == probe_address:
        raise RuntimeError("calculation control and probe must bind different addresses")
    return control_address, probe_address


def _settings() -> dict[str, Any]:
    return {
        "redis_url": os.getenv("REDIS_URL") or "redis://market_writer@localhost:6379/0",
        "prefix": os.getenv("REDIS_KEY_PREFIX") or "marketflow",
        "maxlen": int(os.getenv("REDIS_STREAM_MAXLEN") or 10_000),
    }


async def build_workers(
    store: RedisRuntimeStore, *, pg_store: Any | None,
) -> list[SubstrateWorkerCore]:
    from market_service.substrate_worker.runner import (
        _symbols,
        build_workers,
        governance_from_env,
        pg_strict_from_env,
    )

    return build_workers(
        store, symbols=_symbols(),
        pg_store=pg_store, pg_strict=pg_strict_from_env(),
        governor=governance_from_env(store, pg_store),
        telemetry=kernel_for_runtime(store, pg_store),
    )


async def health(store: RedisRuntimeStore, workers: list[Any]) -> bool:
    missing: list[str] = []
    for w in workers:
        try:
            alive = await store.redis.get(w._supervisor_key)
        except Exception:  # noqa: BLE001 — healthcheck must never crash
            alive = None
        if alive is None:
            missing.append(f"{w.SUBSTRATE_NAME}:{w.symbol}")
    return not missing


class CalcHttpApp:
    def __init__(self, store: RedisRuntimeStore, workers: list[SubstrateWorkerCore]) -> None:
        self.store = store
        self.workers = workers
        self._workers_by_symbol: dict[str, dict[str, SubstrateWorkerCore]] = {}
        for worker in workers:
            names = self._workers_by_symbol.setdefault(worker.symbol, {})
            if worker.SUBSTRATE_NAME in names:
                raise ValueError(f"duplicate resident worker {worker.SUBSTRATE_NAME}:{worker.symbol}")
            names[worker.SUBSTRATE_NAME] = worker
        self._invoke_slots = asyncio.Semaphore(
            max(1, int(os.getenv("SUBSTRATE_INVOKE_CONCURRENCY", "2"))))
        self.telemetry = workers[0].telemetry if workers else None
        self.app = web.Application()
        self.app.router.add_get("/health", self._health)
        self.app.router.add_get("/status", self._status)
        self.app.router.add_get("/telemetry", self._telemetry_status)
        self.app.router.add_get("/governance", self._governance)
        self.app.router.add_post("/invoke", self._invoke)
        self.app.router.add_post("/dispatch-ticket", self._dispatch_ticket)

    async def _governance(self, request: web.Request) -> web.Response:
        """The calculation plane's governance observability surface.

        Reads the FSM's own decision ledger from Redis (latest + recent
        decisions + denials + liveness). The FSM is the sole legality
        authority, so its decisions — allowed AND denied — are the plane's
        audit trail.
        """
        plane = "calculation"
        symbol = request.query.get("symbol", "SOLUSDT").upper()
        substrate = request.query.get("substrate", "").lower()
        latest = await self.store.read("governance.latest", ids={"plane": plane, "symbol": symbol, "name": substrate} if substrate else {"plane": plane, "symbol": symbol})
        history = await self.store.read("governance.stream", ids={"plane": plane, "symbol": symbol}, count=50)
        denials = await self.store.read("governance.denials", ids={"plane": plane, "symbol": symbol}, count=20)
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
        ok = await health(self.store, self.workers)
        symbol = request.query.get("symbol", "SOLUSDT").upper()
        return web.json_response(
            {"status": "ok" if ok else "degraded",
             "workers": [f"{w.SUBSTRATE_NAME}:{w.symbol}" for w in self.workers],
             "governance": {
                 "plane": "calculation",
                 "alive": await self.store.governance_alive("calculation", symbol),
             },
             "telemetry": self.telemetry.health() if self.telemetry else {
                 "status": "unavailable"}},
            status=200 if ok else 503,
        )

    async def _status(self, _request: web.Request) -> web.Response:
        from market_service.substrate_worker.healthcheck import check_starvation
        return web.json_response({
            **await substrate_tools.read_state(
                self.store, _request.query.get("symbol", "SOLUSDT")),
            "starved": await check_starvation(self.store, self.workers),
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
        substrates = body.get("substrates")
        if substrates is not None:
            if not isinstance(substrates, (list, tuple)):
                return web.json_response({"error": "substrates must be a list"}, status=400)
            substrates = [str(n).strip().lower() for n in substrates if str(n).strip()]
            unknown = [n for n in substrates if n not in WORKER_REGISTRY]
            if unknown:
                return web.json_response(
                    {"error": f"unknown substrate worker(s): {sorted(unknown)}",
                     "registered": sorted(WORKER_REGISTRY)}, status=400)
        try:
            from market_service.governance import build_calculation_governor
            governor = build_calculation_governor(self.store)
            ticket = await governor.authorize_dispatch(
                symbol=symbol, requested=substrates or None, dry_run=True)
        except Exception as exc:  # noqa: BLE001 — dry-run never 500s on guard build
            log.warning("dispatch-ticket guard unavailable (%s); failing open", exc)
            return web.json_response({
                "symbol": symbol, "plane": "calculation",
                "allowed": substrates or sorted(WORKER_REGISTRY),
                "rule": "dispatch-observation-unavailable",
            })
        return web.json_response(ticket.to_dict())

    async def _invoke(self, request: web.Request) -> web.Response:
        """Request a cycle report from each selected resident worker."""
        try:
            body = await request.json()
        except (ValueError, TypeError):
            body = {}
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be a JSON object"}, status=400)

        symbol = str(body.get("symbol") or "").strip().upper()
        if not symbol:
            return web.json_response(
                {"error": "symbol is required"}, status=400)

        substrates = body.get("substrates")
        if substrates is not None:
            if not isinstance(substrates, list) or any(
                not isinstance(name, str) or not name.strip() for name in substrates
            ):
                return web.json_response(
                    {"error": "substrates must be a list of non-empty names"}, status=400)
            substrates = [name.strip().lower() for name in substrates]
            unknown = [name for name in substrates if name not in WORKER_REGISTRY]
            if unknown:
                return web.json_response(
                    {"error": f"unknown substrate worker(s): {sorted(unknown)}",
                     "registered": sorted(WORKER_REGISTRY)},
                    status=400)

        configured = self._workers_by_symbol.get(symbol)
        if not configured:
            return web.json_response({"error": f"no configured workers for {symbol}"}, status=400)
        disabled = set(substrates or ()) - configured.keys()
        if disabled:
            return web.json_response(
                {"error": f"worker(s) not enabled for {symbol}: {sorted(disabled)}",
                 "configured": sorted(configured)}, status=400)

        result = await self._invoke_guarded(symbol, substrates)
        return web.json_response(result)

    async def _invoke_guarded(
        self, symbol: str, substrates: list[str] | None,
    ) -> dict[str, Any]:
        """Request cycle reports only for configured, ticket-allowed workers."""
        configured = self._workers_by_symbol.get(symbol, {})
        names = list(dict.fromkeys(substrates or sorted(configured)))
        reports: list[dict[str, Any]] = []
        result: dict[str, Any] = {"symbol": symbol, "invoked": 0, "fired": 0, "reports": reports}
        if not names or any(name not in configured for name in names):
            return result
        try:
            from market_service.governance import build_calculation_governor
            governor = build_calculation_governor(self.store)
            ticket = await governor.authorize_dispatch(symbol=symbol, requested=names)
        except Exception as exc:
            log.warning("dispatch guard unavailable (%s); no resident cycles requested", exc)
            result["dispatch_ticket"] = {
                "plane": "calculation", "symbol": symbol,
                "rule": "dispatch-observation-unavailable",
            }
            return result
        result["dispatch_ticket"] = ticket.to_dict()
        if ticket.deferred or not ticket.allowed:
            return result

        async def _observe(worker: SubstrateWorkerCore) -> dict[str, Any]:
            async with self._invoke_slots:
                return await worker.invoke_control_tick()

        selected = {name: configured[name] for name in names if name in ticket.allowed}
        try:
            for batch in ticket.batches or (ticket.allowed,):
                observations = await asyncio.gather(*(
                    _observe(selected.pop(name)) for name in batch if name in selected
                ), return_exceptions=True)
                for report in observations:
                    if isinstance(report, BaseException):
                        raise report
                    reports.append(report)
        finally:
            try:
                await governor.release_dispatch_lease(symbol=symbol)
            except Exception:
                pass
        result["invoked"] = sum(1 for report in reports if report.get("invoked"))
        result["fired"] = sum(1 for report in reports if report.get("fired"))
        return result


async def run_container() -> int:
    from market_service.substrate_worker.runner import pg_store_from_env

    control_address, probe_address = _listener_addresses()
    s = _settings()
    store = RedisRuntimeStore(s["redis_url"], s["prefix"], s["maxlen"])
    pg_store = None
    workers: list[SubstrateWorkerCore] = []
    runner: web.AppRunner | None = None
    probe_runner: web.AppRunner | None = None
    try:
        pg_store = pg_store_from_env()
        workers = await build_workers(store, pg_store=pg_store)
        if not workers:
            log.error("no substrate workers selected — nothing to run")
            return 1
        http = CalcHttpApp(store, workers)
        port = int(os.getenv("CALC_CONTROL_PORT") or DEFAULT_CONTROL_PORT)
        runner = web.AppRunner(http.app, handler_cancellation=True)
        await runner.setup()
        await web.TCPSite(runner, control_address, port).start()
        _prov = {"GIT_SHA": "unknown", "GIT_DIRTY": "unknown", "BUILD_UTC": "unknown"}
        try:
            with open("/app/BUILD_PROVENANCE", encoding="utf-8") as _fh:
                for _raw in _fh.read().splitlines():
                    _k, _, _v = _raw.partition("=")
                    if _k.strip() in _prov:
                        _prov[_k.strip()] = _v.strip()
        except OSError:
            pass
        log.info("provenance plane=calculation sha=%s dirty=%s built=%s",
                 _prov["GIT_SHA"], _prov["GIT_DIRTY"], _prov["BUILD_UTC"])
        log.info("calculation control plane on %s:%s (%d workers)",
                 control_address, port, len(workers))
        if probe_address is not None:
            from market_service.commands.probe_server import create_app

            probe_runner = web.AppRunner(create_app())
            await probe_runner.setup()
            probe_port = int(os.getenv("PROBE_PORT") or "8050")
            await web.TCPSite(probe_runner, probe_address, probe_port).start()
            log.info("market probe door on %s:%s (tool ns.read)", probe_address, probe_port)
        results = await asyncio.gather(
            *(w.run_forever() for w in workers), return_exceptions=True)
        failures = [r for r in results if isinstance(r, BaseException)]
        return 0 if not failures else 1
    finally:
        if probe_runner is not None:
            try:
                await probe_runner.cleanup()
            except Exception:
                log.exception("probe runner stop failed")
        if runner is not None:
            await runner.cleanup()
        for w in workers:
            try:
                await w.stop()
            except Exception:
                log.exception("worker %s stop failed", w.SUBSTRATE_NAME)
        await store.close()
        if pg_store is not None:
            try:
                await pg_store.close()
            except Exception:
                log.exception("pg store close failed")


async def _once() -> int:
    """One bounded tick per worker (smoke / cold-start bootstrap)."""
    from market_service.substrate_worker.runner import run_once

    return await run_once()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Calculation container")
    parser.add_argument("--once", action="store_true", help="one bounded smoke tick")
    args = parser.parse_args(argv)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.once:
        return asyncio.run(_once())
    return asyncio.run(run_container())


if __name__ == "__main__":
    raise SystemExit(main())
