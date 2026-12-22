"""Calculation control-plane contract — the sanctioned invocation seam.

``POST /invoke`` on the calculation container is the ONLY way a process
outside ``market_service/substrate_worker/`` may request a fire-tick, because
it runs in the workers' own process (own consumer groups, own supervisor
keys). These tests pin the contract that makes it usable as that seam:

1. It observes the same governed resident cycle (strict Postgres, dedupe and
   publish) without driving an extra read or heartbeat.
2. It validates the configured scope; bad requests are different from dormancy.
3. The control and embedded probe use distinct non-wildcard listener addresses.
"""

from __future__ import annotations

import asyncio
import os
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from market_service.governance.contracts import DispatchTicket
from market_service.runtime import history, probe
from market_service.substrate_worker import dain_container
from market_service.substrate_worker.dain_container import CalcHttpApp
from market_service.substrate_worker.density_worker import DensityWorker
from tests.test_substrate_worker_core import _FakeRedis, _FakeStore


async def _wait(awaitable):
    return await asyncio.wait_for(awaitable, timeout=3)


class _ControlledRedis(_FakeRedis):
    """Pin the real reader at XREADGROUP until the test provides a batch."""

    def __init__(self):
        super().__init__()
        self.groups = []
        self.reads = asyncio.Queue()
        self.batches = asyncio.Queue()

    async def xgroup_create(self, stream, group, id=None, mkstream=False):
        self.groups.append((stream, group))

    async def xreadgroup(self, group, consumer, streams, *, count, block, noack):
        self.reads.put_nowait((group, consumer, streams, block, noack))
        return await self.batches.get()


def _dispatch(ticket):
    return SimpleNamespace(authorize_dispatch=AsyncMock(return_value=ticket),
                           release_dispatch_lease=AsyncMock())


@asynccontextmanager
async def _resident_density(pg_write):
    pg = SimpleNamespace(record_substrate_state=pg_write)
    governor = SimpleNamespace(**{
        f"authorize_{gate}": AsyncMock(return_value=SimpleNamespace(allowed=True))
        for gate in ("fire", "publish", "pg_write")
    })
    worker = DensityWorker(_FakeStore(_ControlledRedis()), symbol="SOLUSDT", depth=39,
                           pg_store=pg, pg_strict=True, governor=governor)
    with patch.object(worker, "_backfill_horizons", new_callable=AsyncMock), \
            patch.object(worker, "_cached_evidence", new_callable=AsyncMock, return_value={}), \
            patch.object(worker, "compute", return_value={"measure": 1}):
        loop = asyncio.create_task(worker.run_forever())
        try:
            yield worker
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
            await worker.stop()


class ResidentInvokeTests(unittest.IsolatedAsyncioTestCase):
    async def test_http_reports_the_resident_governed_cycle_and_strict_pg_result(self):
        for pg_error in (None, RuntimeError("fixture PG failure")):
            with self.subTest(pg_error=pg_error):
                pg_write = AsyncMock(side_effect=pg_error)
                async with _resident_density(pg_write) as worker:
                    redis = worker.store.redis
                    expected_read = (worker._group, worker._consumer, {worker._stream: ">"},
                                     worker.read_block_ms, True)
                    self.assertEqual(await _wait(redis.reads.get()), expected_read)
                    app = CalcHttpApp(worker.store, [worker])
                    ticket = DispatchTicket("calculation", "SOLUSDT", allowed=("density",),
                                            batches=(("density",),))
                    dispatch = _dispatch(ticket)
                    started = asyncio.Event()
                    observe = worker.invoke_control_tick

                    async def _observe():
                        started.set()
                        return await observe()

                    with patch("market_service.governance.build_calculation_governor",
                               return_value=dispatch), \
                            patch.object(worker, "invoke_control_tick", side_effect=_observe), \
                            patch("market_service.substrate_worker.tools.invoke_many",
                                  side_effect=AssertionError("legacy invoke must not be called")):
                        async with TestClient(TestServer(app.app)) as client:
                            request = asyncio.create_task(client.post(
                                "/invoke", json={"symbol": "solusdt", "substrates": ["DENSITY"]}))
                            try:
                                await _wait(started.wait())
                                self.assertEqual(worker._ticks, 0)
                                self.assertTrue(redis.reads.empty())
                                redis.batches.put_nowait([
                                    (worker._stream, [("1700000000000-0", {"payload": "{}"})])])
                                response = await _wait(request)
                                self.assertEqual(response.status, 200)
                                data = await response.json()
                            finally:
                                if not request.done():
                                    request.cancel()
                                    await asyncio.gather(request, return_exceptions=True)

                    dispatch.authorize_dispatch.assert_awaited_once_with(
                        symbol="SOLUSDT", requested=["density"])
                    dispatch.release_dispatch_lease.assert_awaited_once_with(symbol="SOLUSDT")
                    self.assertEqual(data["dispatch_ticket"], ticket.to_dict())
                    self.assertEqual((data["invoked"], data["fired"]), (1, 1))
                    self.assertEqual(worker._ticks, 1)
                    self.assertEqual(await _wait(redis.reads.get()), expected_read)
                    self.assertEqual(redis.groups, [(worker._stream, worker._group)])
                    self.assertEqual([(call[0], call[3], call[4]) for call in redis.eval_calls],
                                     [(worker._supervisor_key, "1700000000000-0", "cold_start")])
                    self.assertEqual(worker.compute.call_args.args[1], 39)
                    pg_write.assert_awaited_once()
                    self.assertEqual(pg_write.call_args.args[:2], ("SOLUSDT", "density"))
                    for gate in ("fire", "publish", "pg_write"):
                        getattr(worker.governor, f"authorize_{gate}").assert_awaited_once()
                    report, = data["reports"]
                    if pg_error:
                        self.assertEqual(redis.stream, [])
                        self.assertFalse(report["available"])
                        self.assertEqual(report["dormant_reason"], "pg_insert_failed")
                    else:
                        self.assertEqual(len(redis.stream), 1)
                        self.assertTrue(report["available"])
                        self.assertEqual(report["trigger_source"], "cold_start")

    async def test_cancelled_request_releases_dispatch_without_cancelling_resident_pg(self):
        pg_started, pg_finish, pg_completed = (asyncio.Event() for _ in range(3))

        async def _write(*_args):
            pg_started.set()
            await pg_finish.wait()
            pg_completed.set()

        async with _resident_density(_write) as worker:
            redis = worker.store.redis
            await _wait(redis.reads.get())
            app = CalcHttpApp(worker.store, [worker])
            ticket = DispatchTicket("calculation", "SOLUSDT", allowed=("density",))
            dispatch = _dispatch(ticket)
            started = asyncio.Event()
            observe = worker.invoke_control_tick

            async def _observe():
                started.set()
                return await observe()

            with patch("market_service.governance.build_calculation_governor",
                       return_value=dispatch), \
                    patch.object(worker, "invoke_control_tick", side_effect=_observe):
                request = asyncio.create_task(app._invoke_guarded("SOLUSDT", ["density"]))
                try:
                    await _wait(started.wait())
                    redis.batches.put_nowait([(worker._stream, [("1700000000000-0", {})])])
                    await _wait(pg_started.wait())
                    await _wait(redis.reads.get())  # No wait for PG in the scheduled loop.
                    request.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await _wait(request)
                    self.assertIsNone(worker._control_tick)
                    self.assertFalse(pg_completed.is_set())
                    fire, = worker._tasks
                    self.assertFalse(fire.done())
                    started.clear()
                    busy = asyncio.create_task(worker.invoke_control_tick())
                    await _wait(started.wait())
                    redis.batches.put_nowait([])
                    report = await _wait(busy)
                    self.assertEqual(report["dormant_reason"], "resident_fire_in_progress")
                    self.assertEqual(report["fired"], 0)
                    pg_finish.set()
                    await _wait(fire)
                    self.assertTrue(pg_completed.is_set())
                    self.assertEqual(len(redis.stream), 1)
                finally:
                    if not request.done():
                        request.cancel()
                        await asyncio.gather(request, return_exceptions=True)
            dispatch.release_dispatch_lease.assert_awaited_once_with(symbol="SOLUSDT")

    async def test_one_observer_per_worker_and_cancellation_leaves_the_read_in_place(self):
        async with _resident_density(AsyncMock()) as worker:
            redis = worker.store.redis
            expected_read = await _wait(redis.reads.get())
            first = asyncio.create_task(worker.invoke_control_tick())
            await asyncio.sleep(0)  # First observer is now waiting on the blocked read.
            try:
                duplicate = await worker.invoke_control_tick()
                self.assertFalse(duplicate["invoked"])
                self.assertEqual(duplicate["dormant_reason"], "resident_tick_in_progress")
                self.assertEqual(duplicate["fired"], 0)
            finally:
                first.cancel()
                await asyncio.gather(first, return_exceptions=True)
            self.assertTrue(redis.reads.empty())
            self.assertEqual(worker._ticks, 0)
            second = asyncio.create_task(worker.invoke_control_tick())
            await asyncio.sleep(0)
            redis.batches.put_nowait([])
            report = await _wait(second)
            self.assertTrue(report["invoked"])
            self.assertEqual(report["fired"], 0)
            self.assertEqual(worker._ticks, 1)
            self.assertEqual(await _wait(redis.reads.get()), expected_read)

    async def test_deferred_or_unavailable_ticket_never_observes_a_worker(self):
        store = _FakeStore(_FakeRedis())
        worker = DensityWorker(store, symbol="SOLUSDT")
        app = CalcHttpApp(store, [worker])
        ticket = DispatchTicket("calculation", "SOLUSDT", deferred=True,
                                rule="dispatch-deferred-cross-plane")
        dispatch = _dispatch(ticket)
        with patch.object(worker, "invoke_control_tick", new_callable=AsyncMock) as observe, \
                patch("market_service.governance.build_calculation_governor",
                      return_value=dispatch) as build:
            deferred = await app._invoke_guarded("SOLUSDT", None)
            self.assertEqual(deferred["dispatch_ticket"], ticket.to_dict())
            self.assertEqual((deferred["invoked"], deferred["fired"], deferred["reports"]), (0, 0, []))
            dispatch.authorize_dispatch.assert_awaited_once_with(
                symbol="SOLUSDT", requested=["density"])
            dispatch.release_dispatch_lease.assert_not_awaited()
            build.side_effect = RuntimeError("guard unavailable")
            failed = await app._invoke_guarded("SOLUSDT", None)
            self.assertEqual(failed["dispatch_ticket"]["rule"], "dispatch-observation-unavailable")
            self.assertEqual((failed["invoked"], failed["fired"], failed["reports"]), (0, 0, []))
            observe.assert_not_awaited()

    async def test_ticket_batches_and_concurrency_bound(self):
        store = _FakeStore(_FakeRedis())
        started = asyncio.Queue()
        completed = set()
        active = set()
        hold = {name: asyncio.Event() for name in ("density", "oi", "tape", "anchors", "delta")}
        batch0 = ("density", "tape", "oi")

        def _worker(name):
            async def _observe():
                if name == "anchors":
                    self.assertEqual(completed, set(batch0))
                active.add(name)
                self.assertLessEqual(len(active), 2)
                started.put_nowait(name)
                await hold[name].wait()
                active.remove(name)
                completed.add(name)
                return {"substrate": name, "invoked": True, "fired": 0}
            return SimpleNamespace(symbol="SOLUSDT", SUBSTRATE_NAME=name, telemetry=None,
                                   invoke_control_tick=_observe)

        with patch.dict(os.environ, {"SUBSTRATE_INVOKE_CONCURRENCY": "2"}):
            app = CalcHttpApp(store, [_worker(name) for name in hold])
        ticket = DispatchTicket("calculation", "SOLUSDT", allowed=(*batch0, "anchors"),
                                batches=(batch0, ("anchors",)))
        with patch("market_service.governance.build_calculation_governor",
                   return_value=_dispatch(ticket)):
            request = asyncio.create_task(app._invoke_guarded("SOLUSDT", None))
            try:
                self.assertEqual([await _wait(started.get()) for _ in range(2)], ["density", "tape"])
                self.assertTrue(started.empty())
                hold["tape"].set()
                self.assertEqual(await _wait(started.get()), "oi")
                hold["oi"].set()
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertTrue(started.empty())
                hold["density"].set()
                self.assertEqual(await _wait(started.get()), "anchors")
                hold["anchors"].set()
                data = await _wait(request)
                self.assertEqual([r["substrate"] for r in data["reports"]], list(ticket.allowed))
                self.assertEqual(data["invoked"], 4)
                self.assertTrue(started.empty())
            finally:
                if not request.done():
                    request.cancel()
                    await asyncio.gather(request, return_exceptions=True)


class InvokeValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_disabled_off_scope_and_malformed_requests_are_rejected(self):
        store = _FakeStore(_FakeRedis())
        app = CalcHttpApp(store, [DensityWorker(store, symbol="SOLUSDT")])
        async with TestClient(TestServer(app.app)) as client:
            for body, detail in [
                ({"substrates": ["density"]}, "symbol is required"),
                ({"symbol": "SOLUSDT", "substrates": ["nope"]}, "unknown substrate"),
                ({"symbol": "SOLUSDT", "substrates": ["tape"]}, "not enabled"),
                ({"symbol": "BTCUSDT", "substrates": ["density"]}, "no configured workers"),
                ({"symbol": "SOLUSDT", "substrates": [" "]}, "non-empty names"),
            ]:
                with self.subTest(body=body):
                    resp = await client.post("/invoke", json=body)
                    self.assertEqual(resp.status, 400)
                    self.assertIn(detail, (await resp.json())["error"])

    async def test_configured_but_not_running_is_explicit_nonfire(self):
        store = _FakeStore(_FakeRedis())
        app = CalcHttpApp(store, [DensityWorker(store, symbol="SOLUSDT")])
        async with TestClient(TestServer(app.app)) as client:
            resp = await client.post("/invoke", json={"symbol": "SOLUSDT"})
            self.assertEqual(resp.status, 200)
            data = await resp.json()
            self.assertEqual(data["fired"], 0)
            self.assertEqual(data["reports"][0]["dormant_reason"], "resident_not_running")


class ControlPlaneBindTests(unittest.TestCase):
    _env = {
        "CALC_CONTROL_BIND_HOST": "calculation-control",
        "PROBE_BIND_HOST": "calculation-probe",
        "PROBE_REDIS_URL": "redis://interpret:fixture@redis:6379/0",
    }

    def _resolve(self, addresses):
        return patch.object(dain_container.socket, "gethostbyname_ex",
                            side_effect=lambda host: (host, [], addresses[host]))

    def test_scoped_aliases_resolve_to_distinct_addresses(self):
        with patch.dict(os.environ, self._env, clear=True), self._resolve({
            "calculation-control": ["192.0.2.10"],
            "calculation-probe": ["198.51.100.10"],
        }):
            self.assertEqual(dain_container._listener_addresses(),
                             ("192.0.2.10", "198.51.100.10"))

    def test_aliases_that_select_the_same_interface_are_rejected(self):
        with patch.dict(os.environ, self._env, clear=True), self._resolve({
            "calculation-control": ["192.0.2.10"],
            "calculation-probe": ["192.0.2.10"],
        }), self.assertRaisesRegex(RuntimeError, "different addresses"):
            dain_container._listener_addresses()

    def test_dual_homed_name_and_wildcard_are_not_valid_bind_hosts(self):
        for addresses in (["192.0.2.10", "198.51.100.10"], ["0.0.0.0"]):
            with self.subTest(addresses=addresses), self._resolve({"name": addresses}):
                with self.assertRaises(RuntimeError):
                    dain_container._resolve_bind_address("name")

    def test_embedded_probe_requires_both_bind_hosts(self):
        for missing in ("CALC_CONTROL_BIND_HOST", "PROBE_BIND_HOST"):
            env = {k: v for k, v in self._env.items() if k != missing}
            with self.subTest(missing=missing), patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(RuntimeError, "requires .*_BIND_HOST"):
                    dain_container._listener_addresses()

    def test_without_probe_control_defaults_to_loopback(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(dain_container._listener_addresses(), ("127.0.0.1", None))


class ProbeCredentialTests(unittest.TestCase):
    def test_writer_urls_are_not_fallbacks_for_either_store(self):
        with patch.dict(os.environ, {"REDIS_URL": "redis://writer",
                                     "DATABASE_URL": "postgresql://writer"}, clear=True):
            with self.assertRaisesRegex(RuntimeError, "PROBE_REDIS_URL"):
                probe.open_store()
            with self.assertRaisesRegex(history.HistoryUnavailable, "READER_DATABASE_URL"):
                history.reader_url()

    def test_redis_store_is_opened_with_reader_url(self):
        reader = "redis://interpret:fixture@redis:6379/0"
        with patch.dict(os.environ, {"PROBE_REDIS_URL": reader,
                                     "REDIS_URL": "redis://writer"}, clear=True), \
                patch.object(probe, "RedisRuntimeStore") as store:
            self.assertIs(probe.open_store(), store.return_value)
            self.assertEqual(store.call_args.args[0], reader)


if __name__ == "__main__":
    unittest.main(verbosity=2)
