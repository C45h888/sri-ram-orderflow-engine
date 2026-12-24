"""Regression tests for the shared worker-plane consolidation."""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

from market_service.analysis_worker.analysis_container import AnalysisHttpApp
from market_service.governance import (
    AnalysisGovernanceFSM,
    CalculationGovernanceFSM,
    DispatchTicket,
)
from market_service.worker_plane import books


class SharedBookHelperTests(unittest.TestCase):
    def test_pairs_preserves_deduped_shape_and_depth_slicing(self):
        raw = [[100, 2], ["bad", 1], [99.5, "3"], [99, 4]]
        self.assertEqual(books.pairs(raw), [(100.0, 2.0), (99.5, 3.0), (99.0, 4.0)])
        self.assertEqual(
            books.pairs(raw, depth=2, as_list=True), [[100.0, 2.0]])

    def test_mid_one_sided_and_require_both_variants(self):
        self.assertEqual(books.mid([(100.0, 1.0)], [(101.0, 1.0)]), 100.5)
        self.assertEqual(books.mid([(100.0, 1.0)], []), 100.0)
        self.assertIsNone(books.mid([(100.0, 1.0)], [], require_both=True))


class GovernanceTableTests(unittest.TestCase):
    def test_plane_dispatch_tables_keep_their_rank_and_concurrency(self):
        self.assertEqual(CalculationGovernanceFSM.DISPATCH_LIGHT[:1], ("anchors",))
        self.assertEqual(CalculationGovernanceFSM.DISPATCH_DEFAULT_RANK, 2)
        self.assertEqual(CalculationGovernanceFSM.DISPATCH_INTRA_PARALLEL, 4)
        self.assertEqual(CalculationGovernanceFSM.COMPUTE_CONCURRENCY, 2)
        self.assertEqual(AnalysisGovernanceFSM.DISPATCH_LIGHT[:1], ("stage",))
        self.assertEqual(AnalysisGovernanceFSM.DISPATCH_DEFAULT_RANK, 1)
        self.assertEqual(AnalysisGovernanceFSM.DISPATCH_INTRA_PARALLEL, 2)
        self.assertEqual(AnalysisGovernanceFSM.COMPUTE_CONCURRENCY, 3)


class AnalysisHttpAppTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_ticket_uses_analysis_registry_and_governor(self):
        class _Worker:
            SUBSTRATE_NAME = "regime"
            symbol = "SOLUSDT"
            telemetry = None

        app = AnalysisHttpApp(object(), [_Worker()])
        ticket = DispatchTicket(
            "analysis", "SOLUSDT", allowed=("regime",), batches=(("regime",),),
        )
        governor = type("_Governor", (), {
            "authorize_dispatch": AsyncMock(return_value=ticket),
        })()
        async with TestClient(TestServer(app.app)) as client:
            bad = await client.post(
                "/dispatch-ticket", json={"symbol": "SOLUSDT", "analyses": ["nope"]})
            self.assertEqual(bad.status, 400)
            self.assertIn("unknown analysis worker(s)", (await bad.json())["error"])
            with patch(
                "market_service.governance.build_analysis_governor",
                return_value=governor,
            ):
                good = await client.post(
                    "/dispatch-ticket",
                    json={"symbol": "SOLUSDT", "analyses": ["regime"]},
                )
            self.assertEqual(good.status, 200)
            self.assertEqual(await good.json(), ticket.to_dict())
            governor.authorize_dispatch.assert_awaited_once_with(
                symbol="SOLUSDT", requested=["regime"], dry_run=True)


if __name__ == "__main__":
    unittest.main()
