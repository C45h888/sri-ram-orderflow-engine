"""Stage 2A operator CLIs, with real helpers over fake service clients."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import AsyncMock, Mock, patch

from market_service.commands import operator_inspect, poller_control, telemetry
from market_service.runtime.redis_store import NAMESPACES, Redis, namespace_key

PREFIX = "stage2-test"
ACTIVE_KEY = namespace_key(PREFIX, "poller.active")
REST_KEY = namespace_key(PREFIX, "poller.status")
WS_KEY = namespace_key(PREFIX, "micro.status", venue="futures", symbol="ADAUSDT")
REST_STATUS = {"symbols": ["ETHUSDT"], "source": "poll_symbols_env", "poll_seconds": 5,
               "last_cycle_at": "2026-01-01T00:00:00Z"}
WS_STATUS = {"symbol": "ADAUSDT", "venue": "futures", "state": "running", "updated_at_ms": 100}


class FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        self.bad_reads: set[str] = set()
        self.closed = 0

    async def get(self, key: str) -> str | None:
        self.calls.append(("get", key))
        if key in self.bad_reads:
            raise ConnectionError("offline fixture")
        return self.data.get(key)

    async def set(self, key: str, value: str) -> None:
        self.calls.append(("set", key))
        self.data[key] = value

    async def delete(self, key: str) -> None:
        self.calls.append(("delete", key))
        self.data.pop(key, None)

    async def aclose(self) -> None:
        self.closed += 1


class CliTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.redis = FakeRedis()
        self.env = patch.dict(os.environ, {
            "REDIS_URL": "redis://stage2.invalid/0",
            "REDIS_KEY_PREFIX": PREFIX,
            "SYMBOLS": "btcusdt,ethusdt",
            "POLL_SYMBOLS": "ethusdt",
            "MICROSTRUCTURE_SYMBOL": "adausdt",
            "MICROSTRUCTURE_VENUE": "perps",
            "OPERATOR_CAPTURE_SYMBOL": "XRPUSDT",
            "OPERATOR_CAPTURE_VENUE": "spot",
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.client = patch.object(Redis, "from_url", return_value=self.redis)
        self.open_redis = self.client.start()
        self.addCleanup(self.client.stop)

    def invoke(self, cli, *args: str) -> tuple[int, dict]:
        with redirect_stdout(io.StringIO()) as stdout, redirect_stderr(io.StringIO()) as stderr:
            code = cli.main(list(args))
        self.assertEqual(stderr.getvalue(), "")
        return code, json.loads(stdout.getvalue())

    def seed(self, key: str, payload: object) -> None:
        self.redis.data[key] = json.dumps(payload)


class PollerControlTests(CliTestCase):
    def test_set_status_and_reset_touch_only_the_rest_override(self) -> None:
        self.seed(REST_KEY, REST_STATUS)
        self.seed(WS_KEY, WS_STATUS)
        code, result = self.invoke(poller_control, "set", " bnbusdt, BTCUSDT, BNBUSDT, ")
        self.assertEqual((code, result["status"], result["control_key"]), (0, "ok", ACTIVE_KEY))
        self.assertEqual(json.loads(self.redis.data[ACTIVE_KEY]), ["BNBUSDT", "BTCUSDT"])
        self.assertEqual(self.redis.calls, [("set", ACTIVE_KEY)])

        self.redis.calls.clear()
        code, result = self.invoke(poller_control, "status")
        self.assertEqual((code, result["status"]), (0, "ok"))
        rest = result["rest_poller"]
        self.assertEqual(rest["configured"]["source"], "redis_control")
        self.assertEqual(rest["configured"]["symbols"], ["BNBUSDT", "BTCUSDT"])
        self.assertEqual(rest["observed"], REST_STATUS)
        self.assertEqual(
            result["ws_capture"]["configured"], {"symbol": "ADAUSDT", "venue": "futures"},
        )
        self.assertEqual(result["ws_capture"]["observed"], WS_STATUS)
        self.assertCountEqual(
            self.redis.calls, [("get", key) for key in (ACTIVE_KEY, REST_KEY, WS_KEY)],
        )

        self.redis.calls.clear()
        code, result = self.invoke(poller_control, "reset")
        self.assertEqual(
            (code, result["status"], result["fallback_symbols"]), (0, "ok", ["ETHUSDT"]),
        )
        self.assertEqual(self.redis.calls, [("delete", ACTIVE_KEY)])
        self.assertNotIn(ACTIVE_KEY, self.redis.data)
        self.assertEqual(json.loads(self.redis.data[REST_KEY]), REST_STATUS)
        self.assertEqual(json.loads(self.redis.data[WS_KEY]), WS_STATUS)
        self.assertEqual(self.redis.closed, self.open_redis.call_count)

    def test_blank_set_never_opens_or_mutates_the_store(self) -> None:
        self.seed(ACTIVE_KEY, ["SOLUSDT"])
        for value in ("", " , ,   "):
            with self.subTest(value=value):
                code, result = self.invoke(poller_control, "set", value)
                self.assertEqual((code, result["status"]), (2, "error"))
        self.open_redis.assert_not_called()
        self.assertEqual(json.loads(self.redis.data[ACTIVE_KEY]), ["SOLUSDT"])

    def test_env_precedence_and_absent_projections(self) -> None:
        # Include equal explicit lists: source still records which env won.
        for setting, source, symbols in (
            (" ethusdt ", "poll_symbols_env", ["ETHUSDT"]),
            ("btcusdt,ethusdt", "poll_symbols_env", ["BTCUSDT", "ETHUSDT"]),
            (" , ", "symbols_env", ["BTCUSDT", "ETHUSDT"]),
        ):
            with self.subTest(setting=setting), patch.dict(os.environ, {"POLL_SYMBOLS": setting}):
                code, result = self.invoke(poller_control, "scope")
                self.assertEqual((code, result["status"]), (0, "ok"))
                rest, ws = result["rest_poller"], result["ws_capture"]
                self.assertEqual((rest["configured"]["source"], rest["configured"]["symbols"]),
                                 (source, symbols))
                self.assertIsNone(rest["observed"])
                self.assertIsNone(ws["observed"])
                self.assertEqual((rest["errors"], ws["errors"]), ({}, {}))
        code, result = self.invoke(poller_control, "status")
        self.assertEqual((code, result["status"]), (1, "unavailable"))

    def test_ws_defaults_are_independent_of_the_rest_symbol(self) -> None:
        del os.environ["MICROSTRUCTURE_SYMBOL"]
        del os.environ["MICROSTRUCTURE_VENUE"]
        code, result = self.invoke(poller_control, "scope")
        self.assertEqual(code, 0)
        self.assertEqual(
            result["ws_capture"]["configured"], {"symbol": "SOLUSDT", "venue": "futures"},
        )
        self.assertEqual(result["rest_poller"]["configured"]["symbols"], ["ETHUSDT"])

    def test_override_read_error_is_not_treated_as_env_configuration(self) -> None:
        self.seed(REST_KEY, REST_STATUS)
        self.seed(WS_KEY, WS_STATUS)
        self.redis.bad_reads.add(ACTIVE_KEY)
        code, result = self.invoke(poller_control, "scope")
        self.assertEqual((code, result["status"]), (1, "error"))
        pane = result["rest_poller"]
        self.assertIsNone(pane["configured"]["symbols"])
        self.assertIsNone(pane["configured"]["source"])
        self.assertEqual(pane["configured"]["env_fallback"]["symbols"], ["ETHUSDT"])
        self.assertIn("ConnectionError", pane["errors"]["configured"])
        self.assertEqual(pane["observed"], REST_STATUS)
        self.assertEqual(result["ws_capture"]["observed"], WS_STATUS)

    def test_other_capture_does_not_count_as_observed(self) -> None:
        self.seed(REST_KEY, REST_STATUS)
        self.seed(WS_KEY, {**WS_STATUS, "symbol": "ETHUSDT"})
        code, result = self.invoke(poller_control, "status")
        self.assertEqual((code, result["status"]), (1, "error"))
        self.assertEqual(result["rest_poller"]["observed"], REST_STATUS)
        self.assertIsNone(result["ws_capture"]["observed"])
        self.assertIn("identity", result["ws_capture"]["errors"]["observed"])

    def test_malformed_poller_projection_is_not_an_observation(self) -> None:
        self.seed(REST_KEY, {"symbols": [None]})
        self.seed(WS_KEY, WS_STATUS)
        code, result = self.invoke(poller_control, "status")
        self.assertEqual((code, result["status"]), (1, "error"))
        self.assertIsNone(result["rest_poller"]["observed"])
        self.assertIn("symbol list", result["rest_poller"]["errors"]["observed"])
        self.assertEqual(result["ws_capture"]["observed"], WS_STATUS)


class InspectTests(CliTestCase):
    def setUp(self) -> None:
        super().setUp()
        os.environ["DATABASE_URL"] = "postgresql://stage2.invalid/operator"
        self.pg = Mock(spec_set=["connect", "close", "read_telemetry_events"])
        self.pg.connect = AsyncMock()
        self.pg.close = AsyncMock()
        self.pg.read_telemetry_events = AsyncMock(return_value=[])
        self.open_pg = self.enterContext(
            patch.object(telemetry, "PostgresRuntimeStore", return_value=self.pg),
        )

    def test_namespaces_lists_the_registry_without_opening_a_store(self) -> None:
        code, result = self.invoke(operator_inspect, "namespaces")
        self.assertEqual(code, 0)
        self.assertEqual(list(result["namespaces"]), sorted(NAMESPACES))
        self.assertEqual(result["namespaces"]["micro.status"]["required"], ["state"])
        self.assertEqual(result["namespaces"]["derivatives.latest"]["retention"]["ttl_s"], 300)
        self.open_redis.assert_not_called()
        self.open_pg.assert_not_called()

    def test_telemetry_status_distinguishes_absent_available_and_failed(self) -> None:
        code, result = self.invoke(operator_inspect, "telemetry", "status")
        self.assertEqual(code, 1)
        self.assertFalse(result["available"])
        self.assertIsNone(result["projection_cursor"])
        self.assertTrue(all(row is None for row in result["health"].values()))

        health_key = namespace_key(PREFIX, "telemetry.health", owner="kernel")
        self.seed(health_key, {"status": "healthy"})
        code, result = self.invoke(operator_inspect, "telemetry", "status")
        self.assertEqual(code, 0)
        self.assertEqual(result["health"]["kernel"], {"status": "healthy"})
        self.assertIsNone(result["health"]["capture"])

        self.redis.bad_reads.add(health_key)
        code, result = self.invoke(operator_inspect, "telemetry", "status")
        self.assertEqual(code, 1)
        self.assertEqual(
            result["health"]["kernel"], {"available": False, "error": "ConnectionError"},
        )
        self.assertTrue(all(action == "get" for action, _ in self.redis.calls))

    def test_telemetry_read_is_subject_scoped_bounded_and_does_not_rebuild(self) -> None:
        self.pg.read_telemetry_events.return_value = [{"event_type": "poller_status"}]
        self.seed(namespace_key(PREFIX, "telemetry.latest", plane="ingestion", owner="poller",
                                subject_type="symbol", subject_id="SOLUSDT"), {"state": "running"})
        code, result = self.invoke(
            operator_inspect, "telemetry", "read", "--plane", "ingestion", "--owner", " Poller ",
            "--subject-id", "SOLUSDT", "--limit", "100000",
        )
        self.assertEqual(code, 0)
        self.assertEqual((result["source"], result["count"], result["projection"]),
                         ("postgres", 1, {"state": "running"}))
        self.pg.read_telemetry_events.assert_awaited_once_with(
            plane="ingestion", owner="poller", subject_type="symbol", subject_id="SOLUSDT",
            limit=telemetry.MAX_EVENTS,
        )
        self.pg.close.assert_awaited_once()
        self.assertEqual(self.redis.closed, 1)
        self.assertTrue(all(action == "get" for action, _ in self.redis.calls))

    def test_telemetry_read_absence_and_read_error_are_nonzero(self) -> None:
        args = ("telemetry", "read", "--plane", "capture", "--owner", "capture",
                "--subject-id", "SOLUSDT")
        code, result = self.invoke(operator_inspect, *args)
        self.assertEqual((code, result["available"], result["projection"]), (1, False, None))
        self.pg.read_telemetry_events.side_effect = ConnectionError
        code, result = self.invoke(operator_inspect, *args)
        self.assertEqual((code, result["source"]), (1, "postgres_error:ConnectionError"))

    def test_inspection_does_not_accept_maintenance_or_unscoped_reads(self) -> None:
        for args in (
            ["purge-legacy"],
            ["telemetry", "read", "--plane", "capture", "--owner", "capture",
             "--subject-id", "SOLUSDT", "--rebuild"],
            ["telemetry", "read", "--plane", "capture", "--owner", "capture", "--subject-id", " "],
        ):
            with self.subTest(args=args), redirect_stderr(io.StringIO()) as stderr:
                with self.assertRaises(SystemExit) as ctx:
                    operator_inspect.main(args)
                self.assertEqual(ctx.exception.code, 2)
                self.assertIn("error:", stderr.getvalue())
        self.open_redis.assert_not_called()
        self.open_pg.assert_not_called()


if __name__ == "__main__":
    unittest.main()
