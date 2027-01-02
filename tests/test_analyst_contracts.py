"""Contract tests for the analyst SpecialistReport surface.

These tests exercise the SpecialistReport contract only: JSON round-trip,
typed parse errors, prose-embedded JSON extraction and extraction marking.
They import runtime contracts only, so they run fast without litellm.
"""

from __future__ import annotations

import json
import unittest

from market_service.runtime.contracts import (
    SPECIALIST_REPORT_SCHEMA_VERSION,
    SpecialistReport,
    SpecialistReportParseError,
)

# ---------------------------------------------------------------------------
# SpecialistReportContractTests
# ---------------------------------------------------------------------------


class SpecialistReportContractTests(unittest.TestCase):
    """SpecialistReport.from_llm_text is the boundary between LLM text and typed state."""

    def test_valid_json_round_trips(self):
        raw = json.dumps({
            "summary": "Bullish", "evidence": [{"path": "x.y", "value": 1, "interpretation": "ok"}],
            "confidence": "medium", "limitations": ["small sample"],
            "null_fields": ["a.b"], "cannot_establish": ["trend"],
        })
        report = SpecialistReport.from_llm_text("delta", "r-1", raw)
        self.assertEqual(report.name, "delta")
        self.assertEqual(report.run_id, "r-1")
        self.assertEqual(report.confidence, "medium")
        self.assertEqual(report.schema_version, SPECIALIST_REPORT_SCHEMA_VERSION)
        self.assertEqual(report.extra["null_fields"], ["a.b"])
        roundtrip = SpecialistReport.from_llm_text("delta", "r-1", report.to_json())
        self.assertEqual(roundtrip.to_dict(), report.to_dict())

    def test_invalid_json_raises_parse_error(self):
        with self.assertRaises(SpecialistReportParseError) as ctx:
            SpecialistReport.from_llm_text("delta", "r-1", "not json at all")
        err = ctx.exception
        self.assertEqual(err.specialist, "delta")
        self.assertEqual(err.run_id, "r-1")
        self.assertIn("invalid JSON", err.error)

    def test_empty_string_raises_parse_error(self):
        with self.assertRaises(SpecialistReportParseError):
            SpecialistReport.from_llm_text("delta", "r-1", "")

    def test_missing_required_field_raises(self):
        raw = json.dumps({"evidence": [], "confidence": "low", "limitations": []})  # missing summary
        with self.assertRaises(SpecialistReportParseError) as ctx:
            SpecialistReport.from_llm_text("delta", "r-1", raw)
        self.assertIn("summary", ctx.exception.error)

    def test_invalid_confidence_raises(self):
        raw = json.dumps({"summary": "x", "evidence": [], "confidence": "extreme", "limitations": []})
        with self.assertRaises(SpecialistReportParseError) as ctx:
            SpecialistReport.from_llm_text("delta", "r-1", raw)
        self.assertIn("confidence", ctx.exception.error)

    def test_evidence_item_must_be_object(self):
        raw = json.dumps({"summary": "x", "evidence": ["nope"], "confidence": "low", "limitations": []})
        with self.assertRaises(SpecialistReportParseError):
            SpecialistReport.from_llm_text("delta", "r-1", raw)

    def test_evidence_item_requires_path(self):
        raw = json.dumps({
            "summary": "x",
            "evidence": [{"value": 1, "interpretation": "ok"}],  # no path
            "confidence": "low", "limitations": [],
        })
        with self.assertRaises(SpecialistReportParseError) as ctx:
            SpecialistReport.from_llm_text("delta", "r-1", raw)
        self.assertIn("path", ctx.exception.error)

    def test_reasoning_prose_with_embedded_json_extracts(self):
        # MiniMax reasoning gateways prefix answers with a thinking preamble
        # and fence the JSON in ```json ... ``` blocks. The parser must
        # extract the object and mark it explicitly — never silently.
        raw = (
            " thinking\nLet me analyze the envelope for SOLUSDT...\n\n"
            "```json\n"
            + json.dumps({
                "summary": "Spot demand bullish",
                "evidence": [{"path": "a.b", "value": 1, "interpretation": "ok"}],
                "confidence": "medium",
                "limitations": ["analysis domain degraded"],
                "null_fields": ["c.d"],
            })
            + "\n```\n"
        )
        report = SpecialistReport.from_llm_text("delta_orderflow", "r-1", raw)
        self.assertEqual(report.summary, "Spot demand bullish")
        self.assertTrue(report.extra.get("extracted") is True)

    def test_prose_without_json_still_raises(self):
        raw = (
            " thinking\nI reviewed the envelope. Coverage is incomplete and "
            "I cannot produce a directional assessment from the available"
            " data without inventing values."
        )
        with self.assertRaises(SpecialistReportParseError):
            SpecialistReport.from_llm_text("delta", "r-1", raw)

if __name__ == "__main__":
    unittest.main()
