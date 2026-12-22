"""Supervisor authority — lifecycle + heartbeat of a substrate worker.

SEMANTIC JURISDICTION: this file owns the RUNNING of a worker, not the
meaning:

* ``start`` — ensure consumer groups + register scripts (setup once);
* ``run_forever`` — the data-driven async supervisor loop (blocking reads
  are the only cadence; no timer task); recoverable Redis errors back off;
* ``stop`` — cancel in-flight fire tasks and exit cleanly;
* ``_tick`` — the supervisor heartbeat (TTL-bounded liveness key,
  observability only, never control);
* ``liveness`` / ``fired_count`` — observability accessors.

It does NOT own: read routing (``reader``), worker-owned fire decisions
(``base`` — the worker files own their scheduling; governance owns
coordination), or the worker's market semantics (the subclass file).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any

from market_service.substrate_worker.core.base import SubstrateBase
from market_service.substrate_worker.core.reader import is_recoverable_redis_exc

log = logging.getLogger(__name__)

_READ_BLOCK_MS = 1_000          # XREADGROUP blocking wait (ms)
_SUPERVISOR_MS = 5_000          # supervisor heartbeat TTL (ms)


def _now_ms() -> int:
    return int(time.time() * 1000)


class SupervisorMixin(SubstrateBase):
    """Lifecycle + heartbeat authority (no market semantics)."""

    _control_tick: asyncio.Future[tuple[int, tuple[asyncio.Task[Any], ...]] | str] | None = None

    async def start(self) -> None:
        """One-time setup: create groups + register Lua scripts."""
        await self._ensure_group()
        await self._register_scripts()

    async def run_forever(self) -> int:
        """Async supervisor loop — data-driven, never timer-driven.

        The blocking XREADGROUP reads are the only cadence. On every
        completed read cycle (fired or quiet) the supervisor heartbeat is
        refreshed; ``now_ms`` is read only as an input to age/boundary
        predicates, never to drive work.
        """
        await self.start()
        self._running = True
        try:
            while self._running:
                observer = None
                try:
                    rows = await self._read_once()
                    ws_rows, recovery = await self._read_ws_once()
                    now = _now_ms()
                    observer = self._control_tick
                    if observer is not None and not observer.done():
                        before = self._fired
                        # A busy worker may coalesce this decision into an
                        # existing fire. Do not attribute it to the request.
                        busy = bool(self._tasks)
                    else:
                        observer = None
                    await self._handle_rows(rows, now, ws_rows=ws_rows, recovery=recovery)
                    if observer is not None and not observer.done():
                        observer.set_result("resident_fire_in_progress" if busy else (
                            self._fired - before, tuple(self._tasks)))
                    await self._tick(now)
                except Exception as exc:
                    self._last_error = f"loop: {exc}"
                    if observer is not None and not observer.done():
                        observer.set_result("resident_cycle_failed")
                    if is_recoverable_redis_exc(exc):
                        log.warning("substrate %s loop backed off: %s", self.SUBSTRATE_NAME, exc)
                        await asyncio.sleep(min(5.0, max(0.2, self.read_block_ms / 2_000)))
                    else:
                        log.exception("substrate %s loop iteration failed", self.SUBSTRATE_NAME)
                        await asyncio.sleep(1.0)
            return self._fired
        finally:
            self._running = False
            self._finish_stopped_control_tick()

    async def invoke_control_tick(self) -> dict[str, Any]:
        """Report one normal resident cycle; never read groups or fire here.

        A request reserves at most one observation per worker. The regular
        loop owns stream consumption, scheduling and heartbeat writes as
        before; the caller can wait for its cycle's fire without holding it up.
        """
        if not self._running:
            return await self._control_report(reason="resident_not_running")
        if self._control_tick is not None:
            return await self._control_report(reason="resident_tick_in_progress")
        observer = self._control_tick = asyncio.get_running_loop().create_future()
        try:
            outcome = await observer
            if isinstance(outcome, str):
                return await self._control_report(reason=outcome)
            fired, tasks = outcome
            if tasks:
                # The tasks belong to the resident supervisor, not the HTTP
                # handler. A disconnect must not cancel a fire or PG write.
                await asyncio.gather(*(asyncio.shield(task) for task in tasks),
                                     return_exceptions=True)
            return await self._control_report(fired=fired)
        finally:
            self._control_tick = None

    async def _control_report(
        self, *, fired: int = 0, reason: str | None = None,
    ) -> dict[str, Any]:
        latest = await self._read_own_state()
        state = latest or {}
        return {
            "substrate": self.SUBSTRATE_NAME,
            "symbol": self.symbol,
            "invoked": reason is None,
            "fired": fired,
            "trigger_source": (state.get("trigger") or {}).get("source"),
            "status": state.get("status"),
            "dormant_reason": reason or self._last_dormant_reason,
            "last_error": self._last_error,
            "available": latest is not None,
        }

    def _finish_stopped_control_tick(self) -> None:
        observer = self._control_tick
        if observer is not None and not observer.done():
            observer.set_result("resident_not_running")

    async def _tick(self, now_ms: int) -> None:
        """Supervisor heartbeat — proves liveness in the deployment."""
        try:
            slot_status: dict[str, int] | None = None
            status_fn = getattr(getattr(self, "governor", None),
                                "compute_slot_status", None)
            if callable(status_fn):
                try:
                    slot_status = status_fn()  # type: ignore[assignment]
                except Exception:
                    slot_status = None
            payload = {
                "state": "running",
                "substrate": self.SUBSTRATE_NAME,
                "symbol": self.symbol,
                "pid": os.getpid(),
                "last_fire_ms": self._last_fire_ms,
                "fired": self._fired,
                "last_error": self._last_error,
                "dormant_reason": self._last_dormant_reason,
                "ws_input": self._ws_stream is not None,
                "last_tick_ms": now_ms,
                "compute_slots": slot_status,
            }
            await self._redis.setex(
                self._supervisor_key, self.supervisor_ms // 1000 + 2,
                json.dumps(payload, default=str, separators=(",", ":")),
            )
            self._ticks += 1
            self._liveness = True
        except Exception as exc:
            if is_recoverable_redis_exc(exc):
                self._liveness = False
                log.warning("substrate %s supervisor tick failed: %s",
                            self.SUBSTRATE_NAME, exc)
            else:
                raise

    async def stop(self) -> None:
        self._running = False
        self._finish_stopped_control_tick()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)

    @property
    def liveness(self) -> bool:
        return self._liveness

    @property
    def fired_count(self) -> int:
        return self._fired
