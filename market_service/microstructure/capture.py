"""Isolated Binance depth-event capture for the microstructure ledger.

Primary venue is now **futures (SOL-USDT perps)** via fstream WS — spot is
legacy. This process never imports or changes ``market_service.poller``. It
consumes public depth diffs, bootstraps a local book from REST, and emits
raw deltas plus validated best-quote transitions to the dedicated Redis
namespace. Venue is configurable via MICROSTRUCTURE_VENUE (spot|futures|perps).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Any

import aiohttp

from market_service.clients import BinanceWebSocket, DepthSnapshot
from market_service.microstructure.contracts import DepthDelta
from market_service.microstructure.contracts import MICROSTRUCTURE_SCHEMA_VERSION
from market_service.microstructure.continuity import CONTINUITY_POLICY_VERSION

# Phase S-4 (docs/STATE_CHARTER_SPEC.md) — the transport-liveness status
# family: every state ``_status()`` may report, frozen. The charter test
# asserts each ``_status("...")`` call site resolves to a member of this
# set, so a new transport state is added HERE first.
STATUS_TRANSITIONS: tuple[str, ...] = (
    "starting", "reconnecting", "stopped", "connected", "running", "gap",
)
from market_service.microstructure.ofi import OFIAggregator
from market_service.microstructure.orderbook import BookGapError, OrderBookReconstructor
from market_service.runtime.postgres_store import PostgresRuntimeStore
from market_service.runtime.redis_store import RedisRuntimeStore
from market_service.runtime.scope import Scope
from market_service.telemetry_kernel import kernel_for_runtime

log = logging.getLogger(__name__)


def _positive_env(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


@dataclass(frozen=True)
class MicrostructureSettings:
    redis_url: str
    redis_prefix: str
    symbol: str
    venue: str = "futures"
    stream_maxlen: int = 100_000
    snapshot_levels: int = 1_000
    reconnect_seconds: int = 2
    interval_seconds: int = 10
    websocket_base: str = "wss://fstream.binance.com/ws"
    depth_speed_ms: int = 100
    bootstrap_retries: int = 3
    # Top-N L2 ladder projection carried on every published tape event.
    # The tape encapsulates the L2 evidence the analysis planes need; 0
    # disables the projection (replay of best-quote-only payloads is
    # unchanged). Env: MICROSTRUCTURE_L2_LEVELS.
    l2_depth_levels: int = 20
    # Durable tape: every published event is ALSO appended to Postgres
    # (microstructure_event_tape) when DATABASE_URL is configured, so tape
    # reads are no longer bounded by the volatile Redis stream maxlen.
    # Env: MICROSTRUCTURE_TAPE_POSTGRES ("0" disables even with DATABASE_URL).
    tape_postgres: bool = True
    # Durable retention horizon in hours. A periodic prune deletes tape rows,
    # raw frames, transitions and closed segments older than the floor; the
    # open segment's prefix is pruned too (window-scoped proof only needs the
    # watermark, the predecessor boundary and in-window sequences). 0
    # disables pruning; storage is then unbounded by policy.
    # Env: MICROSTRUCTURE_RETENTION_HOURS.
    retention_hours: int = 48

    @classmethod
    def from_env(cls, symbol: str, venue: str | None = None) -> MicrostructureSettings:
        # Venue: MICROSTRUCTURE_VENUE env wins, else arg, default now futures (perps) per user request.
        # Spot is legacy; futures/perps is primary for SOL-USDT.
        raw_venue = (os.getenv("MICROSTRUCTURE_VENUE") or venue or "futures").lower().strip()
        # Normalize perps aliases
        if raw_venue in ("perps", "perp", "usdm"):
            raw_venue = "futures"
        if raw_venue not in ("spot", "futures"):
            raise ValueError(f"unsupported venue {raw_venue!r} — use spot or futures")
        # WS base per venue
        if raw_venue == "futures":
            default_ws = "wss://fstream.binance.com/ws"
            env_key = "BINANCE_FUTURES_WS_BASE"
        else:
            default_ws = "wss://stream.binance.com:9443/ws"
            env_key = "BINANCE_SPOT_WS_BASE"
        # Snapshot levels — the bootstrap only needs the head of the book to
        # satisfy the snapshot/diff bridging rule; 1000-level fetches are
        # structurally too slow on high-velocity perps (the snapshot arrives
        # after the head has moved thousands of update IDs, which guarantees
        # a BookGapError on the next live delta). 100 for spot, 200 for
        # futures perps — enough to bridge, fast enough to outrun the
        # stream. Operators can still override via env.
        default_snapshot = 200 if raw_venue == "futures" else 100
        # Depth speed: futures exposes @100ms (exact-feed) and @500ms;
        # @1000ms exists ONLY on spot — futures @1000ms subscribes but Binance
        # never sends a frame (verified live: 15s of silence). Default futures
        # goes to @500ms = 2x bootstrap headroom over the exact-feed with
        # still-fresh best-quote events; opt into 100ms via env. Spot keeps
        # @100ms canonical with @1000ms as its own opt-in.
        raw_speed = (os.getenv("MICROSTRUCTURE_DEPTH_SPEED_MS") or "").strip().lower()
        try:
            depth_speed_ms = int(raw_speed) if raw_speed else 0
        except ValueError:
            depth_speed_ms = 0
        if depth_speed_ms <= 0:
            depth_speed_ms = 500 if raw_venue == "futures" else 100
        valid_speeds = (100, 500) if raw_venue == "futures" else (100, 1000)
        if depth_speed_ms not in valid_speeds:
            log.warning(
                "invalid MICROSTRUCTURE_DEPTH_SPEED_MS=%r for venue=%s — "
                "valid=%s, defaulting to %d",
                depth_speed_ms, raw_venue, valid_speeds,
                500 if raw_venue == "futures" else 100,
            )
            depth_speed_ms = 500 if raw_venue == "futures" else 100
        return cls(
            redis_url=os.getenv("REDIS_URL", "redis://market_writer@redis:6379/0"),
            redis_prefix=os.getenv("REDIS_KEY_PREFIX", "marketflow"),
            symbol=symbol.upper(),
            venue=raw_venue,
            stream_maxlen=_positive_env("MICROSTRUCTURE_STREAM_MAXLEN", 100_000),
            snapshot_levels=_positive_env("MICROSTRUCTURE_SNAPSHOT_LEVELS", default_snapshot),
            reconnect_seconds=_positive_env("MICROSTRUCTURE_RECONNECT_SECONDS", 2),
            interval_seconds=_positive_env("MICROSTRUCTURE_INTERVAL_SECONDS", 10),
            websocket_base=os.getenv(env_key, default_ws).rstrip("/"),
            depth_speed_ms=depth_speed_ms,
            bootstrap_retries=_positive_env("MICROSTRUCTURE_BOOTSTRAP_RETRIES", 3),
            l2_depth_levels=_positive_env("MICROSTRUCTURE_L2_LEVELS", 20),
            tape_postgres=(os.getenv("MICROSTRUCTURE_TAPE_POSTGRES", "1").strip().lower()
                           not in ("0", "false", "no", "off")),
            retention_hours=max(0, _positive_env("MICROSTRUCTURE_RETENTION_HOURS", 48)
                                if os.getenv("MICROSTRUCTURE_RETENTION_HOURS", "48").strip()
                                not in ("0", "false", "no", "off") else 0),
        )


class BinanceSpotDepthCapture:
    """One-symbol capture loop with explicit bootstrap and gap recovery."""

    # Backoff bounds (ms). A healthy capture never reconnects — when it
    # does, the backoff escalates with each gap and halves after a stretch
    # of clean deltas, so transient blips cost ~0.5s and chronic issues
    # widen the gap cycle proportionally (capped at 5s).
    _BACKOFF_MIN_MS = 500
    _BACKOFF_MAX_MS = 5_000
    _BACKOFF_SUCCESSES_TO_RESET = 100
    # Leave one second of headroom for the slowest supported frame cadence.
    # A stall must not generate fresh-looking heartbeats on a separate timer.
    _STATUS_HEARTBEAT_S = 4.0

    def __init__(self, settings: MicrostructureSettings):
        self.settings = settings
        self.store = RedisRuntimeStore(settings.redis_url, settings.redis_prefix)
        # Durable tape/continuity seam (optional when DATABASE_URL or
        # tape_postgres is disabled). For an open continuity segment, frame
        # and quote commits are transactional and failure rotates the
        # segment; Redis remains the live projection.
        self._tape: PostgresRuntimeStore | None = None
        self.tape_writes = 0
        self.tape_errors = 0
        self.messages = 0
        self.events = 0
        self.gaps = 0
        self.reconnects = 0
        self.intervals = 0
        self._book: OrderBookReconstructor | None = None
        self._aggregator = OFIAggregator(settings.interval_seconds * 1_000)
        self._last_written_status_state: str | None = None
        self._last_status_at: float | None = None
        # Observational mirror only: the capture state machine above remains
        # the sole owner of capture liveness. Built lazily so a capture
        # process with no DATABASE_URL never opens a PG pool it cannot use.
        self.telemetry: Any | None = None
        self._telemetry_pg: PostgresRuntimeStore | None = None
        self._telemetry_transition_seq = 0
        # Gap-adaptive backoff state (Fix A(iii)). Starts at the floor;
        # doubles per gap, halves per success batch.
        self._backoff_ms = self._BACKOFF_MIN_MS
        self._successes_since_gap = 0
        # Stage 2C durable continuity writer state. The segment is opened only
        # after a successful bootstrap bridge and is fenced by this session id.
        self._writer_session_id = uuid.uuid4().hex
        self._segment_id: str | None = None
        self._next_open_reason = "bootstrap"
        self._persistence_failed = False
        # Periodic durable retention prune (never gates capture).
        self._retention_task: asyncio.Task | None = None

    async def close(self) -> None:
        await self.store.close()
        if self._telemetry_pg is not None:
            await self._telemetry_pg.close()
            self._telemetry_pg = None
        if self._tape is not None:
            await self._tape.close()
            self._tape = None

    def _telemetry_kernel(self) -> Any | None:
        """The capture process's telemetry emitter (built once, lazily)."""
        if self.telemetry is None:
            database_url = os.getenv("DATABASE_URL", "").strip()
            if database_url:
                self._telemetry_pg = PostgresRuntimeStore(database_url)
            self.telemetry = kernel_for_runtime(self.store, self._telemetry_pg)
        return self.telemetry

    async def _emit_status_transition(
        self, payload: dict[str, Any], prior: str | None, state: str,
        transition_id: str | None,
    ) -> None:
        """Mirror one capture transition AFTER the state machine wrote it.

        State transition only — never a per-frame or per-read emission — and
        bounded diagnostics only: the error string is a code-shaped prefix,
        never unbounded exception text.
        """
        telemetry = self._telemetry_kernel()
        if telemetry is None:
            return
        self._telemetry_transition_seq += 1
        occurred_at_ms = max(0, int(payload.get("updated_at_ms") or 0))
        error = payload.get("error")
        try:
            await telemetry.emit_state(
                plane="capture", owner="capture", subject_type="symbol",
                subject_id=str(self.settings.symbol).upper(),
                event_type="capture_status",
                source_sequence=int(payload.get("updated_at_ms") or self._telemetry_transition_seq),
                occurred_at_ms=occurred_at_ms,
                source_ref=transition_id,
                state={
                    "schema_version": payload.get("schema_version"),
                    "venue": payload.get("venue"),
                    "from_state": prior,
                    "to_state": state,
                    "sequence_gaps": payload.get("sequence_gaps"),
                    "reconnects": payload.get("reconnects"),
                    "messages": payload.get("messages"),
                    "tape_errors": payload.get("tape_errors"),
                    "error_code": (str(error)[:200] if error else None),
                },
            )
        except Exception as exc:  # noqa: BLE001 — telemetry never gates capture
            log.warning("capture telemetry emit failed: %s", exc)

    async def _durable_tape(self) -> PostgresRuntimeStore | None:
        """Lazily connect the durable tape writer (None when disabled/failed)."""
        if not self.settings.tape_postgres:
            return None
        database_url = os.getenv("DATABASE_URL", "").strip()
        if not database_url:
            return None
        if self._tape is None:
            self._tape = PostgresRuntimeStore(database_url)
            try:
                await self._tape.connect()
                await self._tape.ensure_microstructure_tape()
                await self._tape.ensure_capture_continuity()
            except Exception as exc:
                log.warning("durable tape connect failed (%s) — falling back to stream-only", exc)
                self.tape_errors += 1
                self._tape = None
                return None
        return self._tape

    def _scope(self) -> Scope:
        return Scope(self.settings.symbol, self.settings.venue)

    def _segment_config(self) -> dict[str, Any]:
        return {
            "policy_version": CONTINUITY_POLICY_VERSION,
            "depth_speed_ms": self.settings.depth_speed_ms,
            "snapshot_levels": self.settings.snapshot_levels,
            "l2_depth_levels": self.settings.l2_depth_levels,
            "interval_seconds": self.settings.interval_seconds,
        }

    async def _begin_segment(self, snapshot_id: int, delta: DepthDelta) -> None:
        """Open a durable segment for the bootstrap bridge (if tape is available)."""
        tape = await self._durable_tape()
        if tape is None:
            self._segment_id = None
            return
        supersede = "unconfirmed_persistence" if self._persistence_failed else "restart"
        try:
            row = await tape.open_capture_segment(
                self._scope(),
                writer_session_id=self._writer_session_id,
                open_reason=self._next_open_reason,
                start_update_id=int(snapshot_id),
                start_exchange_ts_ms=int(delta.exchange_ts_ms) if delta.exchange_ts_ms > 0 else None,
                start_received_ts_ms=int(delta.received_ts_ms),
                opened_observer_ms=int(time.time() * 1000),
                config=self._segment_config(),
                supersede_reason=supersede,
            )
        except Exception as exc:  # noqa: BLE001 — durable proof unavailable, stream continues
            self.tape_errors += 1
            self._persistence_failed = True
            self._segment_id = None
            log.warning("capture segment open failed (%s) — continuation evidence unavailable", exc)
            return
        self._segment_id = row["segment_id"]
        self._persistence_failed = False

    async def _close_segment(self, reason: str) -> None:
        segment_id = self._segment_id
        if segment_id is None:
            return
        self._segment_id = None
        tape = await self._durable_tape()
        if tape is None:
            self._persistence_failed = True
            return
        try:
            await tape.close_capture_segment(
                self._scope(), segment_id,
                writer_session_id=self._writer_session_id,
                close_reason=reason,
                closed_observer_ms=int(time.time() * 1000),
            )
        except Exception as exc:  # noqa: BLE001 — next open supersedes as unconfirmed
            self.tape_errors += 1
            self._persistence_failed = True
            log.warning("capture segment close failed (%s)", exc)

    async def _commit_frame(
        self, delta: DepthDelta, event: Any | None,
        before_id: int, after_id: int,
    ) -> None:
        if self._segment_id is None:
            return
        tape = await self._durable_tape()
        if tape is None:
            self._persistence_failed = True
            self._segment_id = None
            raise RuntimeError("durable capture tape unavailable")
        payload = delta.to_dict()
        digest = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("ascii")
        ).hexdigest()
        try:
            await tape.commit_capture_frame(
                self._scope(), self._segment_id,
                writer_session_id=self._writer_session_id,
                first_update_id=int(delta.first_update_id),
                final_update_id=int(delta.final_update_id),
                previous_update_id=delta.previous_update_id,
                book_update_id_before=int(before_id),
                book_update_id_after=int(after_id),
                exchange_ts_ms=int(delta.exchange_ts_ms),
                received_ts_ms=int(delta.received_ts_ms),
                observer_ms=int(time.time() * 1000),
                payload_digest=digest,
                quote_event_payload=event.to_dict() if event is not None else None,
            )
            if event is not None:
                self.tape_writes += 1
        except Exception as exc:  # noqa: BLE001 — fail closed and rotate segment
            self.tape_errors += 1
            self._persistence_failed = True
            self._segment_id = None
            if self.tape_errors % 50 == 1:
                log.warning("durable capture commit failed (%s) — rotating segment", exc)
            raise RuntimeError("capture continuity persistence failed") from exc

    async def _persist_transition(self, prior: str | None, state: str, payload: dict) -> bool:
        if not self.settings.tape_postgres:
            return True
        tape = await self._durable_tape()
        if tape is None:
            return False
        error = payload.get("error")
        error_code = None
        if error:
            error_code = str(error).split(":", 1)[0].strip()[:64] or None
        try:
            await tape.insert_capture_transition(
                self._scope(),
                writer_session_id=self._writer_session_id,
                segment_id=self._segment_id,
                from_state=prior,
                to_state=state,
                observer_at_ms=int(payload.get("updated_at_ms") or time.time() * 1000),
                error_code=error_code,
            )
        except Exception as exc:  # noqa: BLE001 — proof fails closed, capture continues
            self.tape_errors += 1
            self._persistence_failed = True
            log.warning("durable capture transition failed (%s)", exc)
            return False
        return True

    _RETENTION_PRUNE_INTERVAL_S = 900.0

    async def _prune_once(self) -> dict[str, int] | None:
        """One retention prune pass; None when disabled or tape unavailable."""
        if self.settings.retention_hours <= 0 or not self.settings.tape_postgres:
            return None
        tape = await self._durable_tape()
        if tape is None:
            return None
        return await tape.prune_capture_retention(
            self._scope(), retention_ms=self.settings.retention_hours * 3_600_000,
        )

    async def _retention_loop(self) -> None:
        """Prune durable capture history on a fixed cadence, never fatally."""
        try:
            while True:
                try:
                    pruned = await self._prune_once()
                    if pruned and any(pruned.values()):
                        log.info("capture retention prune: %s", pruned)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 — retention never gates capture
                    log.warning("capture retention prune failed (%s)", exc)
                await asyncio.sleep(self._RETENTION_PRUNE_INTERVAL_S)
        except asyncio.CancelledError:
            pass

    def _record_success(self) -> None:
        """One clean delta: nudge the backoff down toward the floor."""
        self._successes_since_gap += 1
        if (
            self._successes_since_gap >= self._BACKOFF_SUCCESSES_TO_RESET
            and self._backoff_ms > self._BACKOFF_MIN_MS
        ):
            self._backoff_ms = max(self._BACKOFF_MIN_MS, self._backoff_ms // 2)
            self._successes_since_gap = 0

    def _record_gap(self) -> int:
        """One gap: double the backoff up to the cap. Returns new value."""
        self._backoff_ms = min(self._BACKOFF_MAX_MS, max(self._BACKOFF_MIN_MS, self._backoff_ms * 2))
        self._successes_since_gap = 0
        return self._backoff_ms

    async def run_forever(self) -> None:
        telemetry = self._telemetry_kernel()
        if telemetry is not None:
            # Local, non-recursive lifecycle receipt (health, never an event).
            await telemetry.record_lifecycle(
                "started", process="capture",
                durable=self._telemetry_pg is not None,
            )
        if self.settings.tape_postgres and self.settings.retention_hours > 0:
            self._retention_task = asyncio.create_task(self._retention_loop())
        await self._status("starting")
        try:
            async with aiohttp.ClientSession() as session:
                while True:
                    try:
                        await self._run_connection(session)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001 — capture must survive any transport fault and reconnect
                        self.reconnects += 1
                        self._book = None
                        self._aggregator.discard()
                        backoff_ms = self._record_gap()
                        if self._next_open_reason != "gap":
                            self._next_open_reason = (
                                "persistence_recovery" if self._persistence_failed else "reconnect"
                            )
                        log.warning(
                            "microstructure capture %s reconnecting after %s: %s "
                            "(backoff=%dms reconnects=%d)",
                            self.settings.symbol, type(exc).__name__, exc,
                            backoff_ms, self.reconnects,
                        )
                        await self._status("reconnecting", error=f"{type(exc).__name__}: {exc}")
                        await asyncio.sleep(backoff_ms / 1000.0)
        finally:
            if self._retention_task is not None:
                self._retention_task.cancel()
            await self._status("stopped")
            await self.close()

    async def _run_connection(self, session: aiohttp.ClientSession) -> None:
        # Depth stream speed is configurable via MICROSTRUCTURE_DEPTH_SPEED_MS
        # (futures: 100ms exact / 500ms stable; spot: 100ms / 1000ms).
        stream = f"{self.settings.symbol.lower()}@depth@{self.settings.depth_speed_ms}ms"
        url = f"{self.settings.websocket_base}/{stream}"
        async with session.ws_connect(url, heartbeat=20, receive_timeout=60) as ws:
            await self._status("connected")
            # Single-receiver bootstrap. The previous design ran a concurrent
            # ``_drain_ws_into_queue`` task against the SAME websocket while
            # the main loop awaited on it — aiohttp does not support two
            # concurrent receivers, and on SOL-USDT perps at 100ms cadence
            # that race silently dropped deltas, guaranteeing the
            # ``first_update_id > last_update_id + 1`` BookGapError on every
            # reconnect → the stuck "waiting" cycle seen in production.
            # Now exactly ONE task reads the socket: first the bootstrap
            # (snapshot-first with the canonical straddle rule), then this
            # main loop. No side channel, no queue, no drops.
            await self._bootstrap(ws)
            await self._status("running")
            async for message in ws:
                if message.type != aiohttp.WSMsgType.TEXT:
                    if message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING,
                                        aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                delta = self._decode_delta(message.data)
                if delta is not None:
                    await self._apply_and_publish(delta)
            # aiohttp normally ends iteration on CLOSE without yielding it.
            # Take the same discard / status / backoff path as a transport fault.
            raise ConnectionError("Binance depth websocket closed")

    async def _receive_delta(self, ws: aiohttp.ClientWebSocketResponse) -> DepthDelta | None:
        message = await ws.receive()
        if message.type != aiohttp.WSMsgType.TEXT:
            raise ConnectionError("Binance depth websocket did not yield text")
        return self._decode_delta(message.data)

    def _decode_delta(self, raw: str) -> DepthDelta | None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return None
        if not isinstance(payload, dict) or payload.get("e") != "depthUpdate":
            return None
        received = int(time.time() * 1000)
        delta = DepthDelta.from_binance(payload, venue=self.settings.venue, received_ts_ms=received)
        if delta.symbol != self.settings.symbol:
            raise ValueError("depth frame belongs to a different instrument")
        self.messages += 1
        return delta

    async def _bootstrap(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Snapshot-first, single-receiver sync with the canonical straddle rule.

        The socket is ALREADY connected and THIS method + the main loop are
        the ONLY two receivers over its lifetime — never two at once (the
        previous concurrent drain task was the root cause of the perpetual
        BookGapError / reconnecting loop).

        Sync protocol (canonical Binance diff-depth):

          1. Fetch the REST snapshot FIRST. Deltas that arrive while the
             snapshot request is in flight are held in arrival order inside
             aiohttp's single websocket reader — nothing races them away.
          2. Read deltas from the socket. Skip anything fully inside the
             snapshot (``final_update_id <= snapshot_id`` — already
             reflected in the snapshot state, kept only in the raw ledger).
          3. The first advancing delta must bridge the snapshot (S):
             futures require ``pu <= S < u``; spot requires ``U <= S+1 <= u``.
             Retry with a fresh snapshot if this bridge was lost.

        Retries are bounded by ``bootstrap_retries``; exhausting them raises
        BookGapError (which the reconnect loop handles).
        """
        attempts = max(1, self.settings.bootstrap_retries)
        # WS-owned client: this is the ONLY path the capture uses to touch
        # Binance (frame stream + REST snapshot cut). It does not reuse the
        # poller/analysis REST client — that has point-in-time-slice semantics
        # and must NOT be the authority for a WS tape bootstrap.
        ws_client = BinanceWebSocket(venue=self.settings.venue, depth_speed_ms=self.settings.depth_speed_ms)
        for attempt in range(attempts):
            t0 = time.monotonic()
            snapshot: DepthSnapshot = await ws_client.fetch_snapshot(
                self.settings.symbol, levels=self.settings.snapshot_levels,
            )
            bootstrap_fetch_ms = int((time.monotonic() - t0) * 1000)
            snapshot_id = snapshot.update_id
            # Reset (or first-build) the live book from the REST cut.
            self._book = OrderBookReconstructor(
                self.settings.symbol, self.settings.venue,
                l2_depth_levels=self.settings.l2_depth_levels,
            )
            self._book.bootstrap(
                {"lastUpdateId": snapshot.update_id, "bids": snapshot.bids, "asks": snapshot.asks},
                received_ts_ms=int(time.time() * 1000),
            )
            bridge_lost = False
            while True:
                delta = await self._receive_delta(ws)
                if delta is None:
                    continue
                if delta.final_update_id <= snapshot_id:
                    # Already inside the snapshot; keep raw evidence only.
                    await self.store.publish("micro.raw", delta.to_dict(), ids={"venue": self.settings.venue, "symbol": self.settings.symbol}, maxlen=self.settings.stream_maxlen)
                    continue
                if self.settings.venue == "futures":
                    # The frame already advances past S. Its predecessor
                    # must lie on or before the cut; futures U need not be S+1.
                    pu = delta.previous_update_id
                    if pu is None or not 0 <= pu <= snapshot_id:
                        bridge_lost = True
                        break
                else:
                    # Spot: the bridge must straddle snapshot_id + 1.
                    if delta.first_update_id > snapshot_id + 1:
                        bridge_lost = True
                        break
                # Bridge: the straddling delta. Applying it makes the
                # local book continuous with the live stream.
                log.info(
                    "bootstrap %s bridge: snapshot_id=%d delta U=%d u=%d pu=%s",
                    self.settings.symbol, snapshot_id,
                    delta.first_update_id, delta.final_update_id,
                    delta.previous_update_id,
                )
                await self._begin_segment(snapshot_id, delta)
                await self._apply_and_publish(delta, bridging=True)
                head_velocity_ids_per_sec = (
                    max(0, self._book.last_update_id - snapshot_id)
                    / max(0.001, time.monotonic() - t0)
                )
                log.info(
                    "bootstrap %s bridged at attempt %d: snapshot_id=%d "
                    "book_id=%d fetch_ms=%d head_velocity≈%.0f id/s",
                    self.settings.symbol, attempt + 1, snapshot_id,
                    self._book.last_update_id, bootstrap_fetch_ms,
                    head_velocity_ids_per_sec,
                )
                return
            if bridge_lost:
                self._book = None
                log.info(
                    "bootstrap %s attempt %d: bridge lost (snapshot_id=%d, "
                    "next delta started past it) fetch_ms=%d — retrying",
                    self.settings.symbol, attempt + 1, snapshot_id,
                    bootstrap_fetch_ms,
                )
                continue
        raise BookGapError("could not bootstrap local order book")

    async def _apply_and_publish(
        self, delta: DepthDelta, *, bridging: bool = False,
    ) -> None:
        """Apply a frame to the live book, then publish all evidence.

        ``bridging`` is the bootstrap splice: the straddle frame starts
        before the REST cut (U < S) — a legitimate rewind, not an
        out-of-order arrival. Only the bootstrap path may set it.
        """
        if self._book is None:
            await self.store.publish("micro.raw", delta.to_dict(), ids={"venue": self.settings.venue, "symbol": self.settings.symbol}, maxlen=self.settings.stream_maxlen)
            return
        previous_id = self._book.last_update_id
        try:
            event = self._book.apply(delta, bridging=bridging)
        except BookGapError:
            self.gaps += 1
            self._aggregator.discard()
            self._next_open_reason = "gap"
            await self._status("gap", error="depth sequence gap")
            raise
        book_after = self._book.last_update_id
        if self._segment_id is not None:
            await self._commit_frame(delta, event, previous_id, book_after)
        await self.store.publish("micro.raw", delta.to_dict(), ids={"venue": self.settings.venue, "symbol": self.settings.symbol}, maxlen=self.settings.stream_maxlen)
        if book_after == previous_id:
            return  # A duplicate is raw evidence, not a liveness heartbeat.
        self._record_success()
        quote = self._book.last_quote
        if quote is not None:
            await self.store.publish("micro.book", quote.to_dict(), ids={"venue": self.settings.venue, "symbol": self.settings.symbol})
        if event is not None:
            self.events += 1
            await self.store.publish("micro.events", event.to_dict(), ids={"venue": self.settings.venue, "symbol": self.settings.symbol}, maxlen=self.settings.stream_maxlen)
            for interval in self._aggregator.add(event):
                self.intervals += 1
                await self.store.publish("micro.ofi", interval.to_dict(), ids={"venue": self.settings.venue, "symbol": self.settings.symbol}, maxlen=self.settings.stream_maxlen)
        if not bridging and (self._last_status_at is None
                             or time.monotonic() - self._last_status_at >= self._STATUS_HEARTBEAT_S):
            await self._status("running")

    async def _status(self, state: str, *, error: str | None = None) -> None:
        now = time.monotonic()
        payload: dict[str, Any] = {
            "schema_version": MICROSTRUCTURE_SCHEMA_VERSION,
            "symbol": self.settings.symbol,
            "venue": self.settings.venue,
            "state": state,
            "updated_at_ms": int(time.time() * 1000),
            "messages": self.messages,
            "best_quote_events": self.events,
            "completed_ofi_intervals": self.intervals,
            "ofi_interval_seconds": self.settings.interval_seconds,
            "sequence_gaps": self.gaps,
            "l2_depth_levels": self.settings.l2_depth_levels,
            "tape_postgres": self.settings.tape_postgres,
            "tape_writes": self.tape_writes,
            "tape_errors": self.tape_errors,
            "reconnects": self.reconnects,
            "last_update_id": self._book.last_update_id if self._book else None,
            "error": error,
        }
        await self.store.publish("micro.status", payload, ids={"venue": self.settings.venue, "symbol": self.settings.symbol})
        self._last_status_at = now
        # Event-driven status ledger: append ONE entry only on a state
        # transition (running -> gap -> reconnecting -> running ...). The
        # wake worker blocks on this stream to fire capture-recovery wakes
        # WITHOUT polling — the entry time is carried in the stream id, and
        # the payload carries the transition itself.
        if self._last_written_status_state != state:
            prior = self._last_written_status_state
            self._last_written_status_state = state
            if state != "running" and self._segment_id is not None:
                await self._close_segment({
                    "gap": "gap", "reconnecting": "reconnect", "stopped": "stopped",
                }.get(state, "reconnect"))
            durable_ok = await self._persist_transition(prior, state, payload)
            transition_payload = dict(payload)
            transition_payload["from_state"] = prior
            transition_payload["to_state"] = state
            transition_id: str | None = None
            try:
                stream_id = await self.store.publish("micro.status.events", transition_payload, ids={"venue": self.settings.venue, "symbol": self.settings.symbol}, maxlen=self.settings.stream_maxlen)
                transition_id = str(stream_id) if stream_id is not None else None
            except Exception:
                # A failed transition append must NEVER break the capture
                # loop or its status bookkeeping. The latest-key status is
                # already written; the transition ledger is best-effort.
                pass
            # The transition above is the CAPTURE state machine's decision;
            # telemetry mirrors it afterwards and cannot undo it.
            await self._emit_status_transition(
                payload, prior, state, transition_id,
            )
            if not durable_ok and state == "running" and self._segment_id is not None:
                raise RuntimeError("durable capture transition unavailable")


async def main_async(symbol: str, venue: str | None = None) -> int:
    settings = MicrostructureSettings.from_env(symbol, venue=venue)
    capture = BinanceSpotDepthCapture(settings)
    log.info("capture venue=%s symbol=%s ws=%s", settings.venue, settings.symbol, settings.websocket_base)
    await capture.run_forever()
    return 0


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Isolated Binance microstructure capture (spot or futures perps)")
    parser.add_argument("symbol", nargs="?", default="SOLUSDT")
    parser.add_argument("--venue", default=None, help="spot or futures (defaults to MICROSTRUCTURE_VENUE or futures)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    return asyncio.run(main_async(args.symbol, venue=args.venue))


if __name__ == "__main__":
    raise SystemExit(main())
