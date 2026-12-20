"""Regression guard for the scheduled data plane's OOAgent independence."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path
from textwrap import dedent


class DataPlaneBoundaryTests(unittest.TestCase):
    def test_enabled_governors_and_real_warm_up_without_ooagent(self):
        # Do not reuse the test process: conftest and legacy tests can have
        # loaded both the engine and the graph before the block is installed.
        result = subprocess.run(
            [sys.executable, "-c", dedent("""
                import asyncio
                import os
                import sys
                from unittest.mock import AsyncMock, Mock, patch

                sys.modules["market_service.nooa_harness"] = None
                os.environ.update(SUBSTRATE_GOVERNANCE="1", ANALYSIS_GOVERNANCE="1",
                                  POLLER_DERIV_TTL_S="300")

                from market_service.analysis_worker.runner import governance_from_env as analysis
                from market_service.poller import _warm_one_symbol
                from market_service.substrate_worker.runner import governance_from_env as calc

                store = Mock(publish=AsyncMock())
                assert calc(store).fsm.manifest_for("tape").allowed_sections == (
                    "bucketed_cvd", "correlation", "flow", "turnover",
                )
                assert analysis(store).fsm.manifest_for("regime").allowed_sections == ("regime",)

                client = Mock(
                    fut_open_interest_history=AsyncMock(return_value=[{"sum_open_interest": "42"}]),
                    fut_taker_buy_sell=AsyncMock(side_effect=RuntimeError("fixture failure")),
                    fut_top_long_short_accounts=AsyncMock(return_value=[]),
                    fut_long_short_ratio=AsyncMock(return_value=[]),
                    fut_klines=AsyncMock(return_value=[]),
                    fut_funding=AsyncMock(return_value={"last_funding_rate": "0.0001"}),
                    fut_funding_history=AsyncMock(return_value=[]),
                    spot_24h=AsyncMock(),
                )
                with patch("market_service.clients.binance_derivatives.time.time", return_value=1234):
                    asyncio.run(_warm_one_symbol(client, store, "SOLUSDT", cross_asset=False))

                client.fut_open_interest_history.assert_awaited_once_with("SOLUSDT", period="5m", limit=48)
                client.fut_taker_buy_sell.assert_awaited_once_with("SOLUSDT", period="5m", limit=48)
                client.fut_top_long_short_accounts.assert_awaited_once_with("SOLUSDT", period="5m", limit=12)
                client.fut_long_short_ratio.assert_awaited_once_with("SOLUSDT", period="5m", limit=12)
                client.fut_klines.assert_awaited_once_with("SOLUSDT", interval="5m", limit=48)
                client.fut_funding.assert_awaited_once_with("SOLUSDT")
                client.fut_funding_history.assert_awaited_once_with("SOLUSDT", limit=30)
                client.spot_24h.assert_not_called()
                store.publish.assert_awaited_once_with("derivatives.latest", {
                    "schema_version": 1,
                    "observed_at_ms": 1234000,
                    "futures": {
                        "oi_history": [{"sum_open_interest": "42"}],
                        "taker_buy_sell": None,
                        "top_ls": [], "global_ls": [], "klines": [],
                        "funding": {"last_funding_rate": "0.0001"}, "funding_history": [],
                    },
                    "cross_asset": {"tickers_24h": [], "funding": []},
                }, ids={"symbol": "SOLUSDT"})
            """)],
            cwd=Path(__file__).resolve().parents[1],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_legacy_paths_reexport_the_same_objects(self):
        from market_service.calculations import adapter_contracts
        from market_service.clients import binance_derivatives
        from market_service.nooa_harness import contracts, pipeline_interpretation

        for name in contracts.__all__:
            self.assertIs(getattr(contracts, name), getattr(adapter_contracts, name))
        self.assertIs(pipeline_interpretation.fetch_derivative_evidence,
                      binance_derivatives.fetch_derivative_evidence)
        self.assertIs(pipeline_interpretation.MACRO_SYMBOLS, binance_derivatives.MACRO_SYMBOLS)
