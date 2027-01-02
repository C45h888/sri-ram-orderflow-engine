"""Interaction-plane contract tests — parsing envelope and budgets.

No live Redis/Postgres/Binance: parsing is pure. What remains pins the
envelope the runtime probe speaks; the old prompt/segment layers were
retired with the old OO runtime.
"""

from __future__ import annotations

import unittest

from market_service.interaction_plane import parsing


class ParsingEnvelopeTests(unittest.TestCase):
    def test_wrap_result_names_nulls_and_receipt(self):
        env = parsing.wrap_result(
            "market.read", {"a": 1, "b": None}, segment="ledger", mode="snapshot")
        self.assertEqual(env["tool"], "market.read")
        self.assertEqual(env["status"], "ok")
        self.assertIn("b", env["null_fields"])
        self.assertIn("truncated", env["budget_receipt"])
        self.assertNotIn("parse_warning", env)

    def test_full_mode_carries_human_only_warning(self):
        env = parsing.wrap_result(
            "market.read", {"a": 1}, segment="ledger", mode="full")
        self.assertIn("parse_warning", env)
        self.assertIn("human_only_warning", env["budget_receipt"])

    def test_full_is_human_only(self):
        self.assertIn("full", parsing.HUMAN_ONLY_MODES)

    def test_truncation_is_explicit(self):
        big = {"rows": list(range(10_000))}
        data, receipt = parsing.truncate_data(big, segment="ledger", mode="snapshot")
        self.assertTrue(receipt["truncated"])
        self.assertTrue(data.get("_truncated") or data.get("rows", {}).get("__truncated__"))

    def test_empty_read_returns_surfaces_as_data(self):
        surfaces = {"surfaces": [{"surface": "collated_latest", "present": False}],
                    "available_surfaces": [], "read_tools": {"market.read": "x"}}
        env = parsing.empty_read(
            tool="market.read", segment="ledger", mode="snapshot",
            symbol="SOLUSDT", surfaces=surfaces)
        self.assertEqual(env["status"], "empty")
        self.assertIn("surfaces", env["data"])
        self.assertIn("read_tools", env["data"])


if __name__ == "__main__":
    unittest.main()
