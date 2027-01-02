"""Tool-first invocation system tests — tools.py and CLI routing."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from market_service.substrate_worker import WORKER_REGISTRY, tools
from tests.test_substrate_worker_core import _FakeRedis, _FakeStore


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _rows(n=2, start_ms=1_700_000_000_000):
    return [{"id": f"{start_ms + i}-0", "fields": {}} for i in range(n)]


class ToolRegistryTests(unittest.TestCase):
    def test_tool_names_cover_registry(self):
        self.assertEqual(
            sorted(t.split(".", 1)[1] for t in tools.invoke_tool_names()),
            sorted(WORKER_REGISTRY),
        )
        self.assertEqual(tools.READ_TOOL, "substrate.read")


class InvokeTests(unittest.TestCase):
    def test_invoke_cold_start_fires_and_reports(self):
        store = _FakeStore(_FakeRedis(rows=_rows()))
        report = _run(tools.invoke(store, "SOLUSDT", "density"))
        self.assertTrue(report["invoked"])
        self.assertEqual(report["fired"], 1)
        self.assertEqual(report["trigger_source"], "cold_start")
        self.assertTrue(report["available"])

    def test_invoke_unknown_is_structured(self):
        report = _run(tools.invoke(_FakeStore(_FakeRedis()), "SOLUSDT", "nope"))
        self.assertFalse(report["invoked"])
        self.assertIn("unknown substrate", report["error"])

    def test_invoke_many_reports_per_worker(self):
        store = _FakeStore(_FakeRedis(rows=_rows()))
        out = _run(tools.invoke_many(store, "SOLUSDT", ["density", "tape", "nope"]))
        self.assertEqual(out["symbol"], "SOLUSDT")
        self.assertEqual(out["invoked"], 2)
        self.assertEqual(len(out["reports"]), 3)

    def test_read_state_compact_and_full(self):
        payload = {"substrate": "tape", "symbol": "SOLUSDT", "status": "healthy",
                   "computed_at_ms": 1_700_000_001_000,
                   "trigger": {"source": "probe", "predicates": {}},
                   "output": {"spot_flow": {}}}
        store = _FakeStore(_FakeRedis(latest=payload))

        async def _per_substrate(substrate: str, symbol: str):
            return payload if substrate == "tape" else None

        store.read_substrate_latest = _per_substrate  # type: ignore[method-assign]
        compact = _run(tools.read_state(store, "SOLUSDT", substrates=["tape"]))
        entry = compact["substrates"]["tape"]
        self.assertEqual(
            set(entry), {"available", "status", "trigger_source", "age_ms",
                         "computed_at_ms"})
        self.assertEqual(entry["trigger_source"], "probe")
        full = _run(tools.read_state(store, "SOLUSDT", substrates=["tape"],
                                     mode="full"))
        self.assertEqual(full["substrates"]["tape"]["status"], "healthy")
        missing = _run(tools.read_state(store, "SOLUSDT", substrates=["nope"]))
        self.assertEqual(missing["substrates"]["nope"], {"available": False})

    def test_read_state_snapshot_covers_registry(self):
        snap = _run(tools.read_state(_FakeStore(_FakeRedis()), "SOLUSDT"))
        self.assertEqual(set(snap["substrates"]), set(WORKER_REGISTRY))
        self.assertEqual(snap["substrates"]["density"], {"available": False})


if __name__ == "__main__":
    unittest.main(verbosity=2)
