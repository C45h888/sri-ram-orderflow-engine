"""Phase 34-1 release-matrix fixture validation.

These tests pin the evidence bundle itself: every required disposition is
present, request identity is preserved, non-ok results are null, the live OK
fixture matches the typed success contract, and no fixture introduces a
compute fallback.
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from market_service.market_calculation.contracts import parse_request
from market_service.market_calculation.results import validate_success

ROOT = Path(__file__).resolve().parents[1]
# The stage evidence bundles live under docs/artifacts/ (the canonical
# home of the release-matrix evidence). Keep this path in step with the
# bundle location — a stale pointer here silently reads no evidence.
ARTIFACT = ROOT / "docs" / "artifacts" / "hermes-stage34-20261224134310"
FIXTURES = ARTIFACT / "fixtures"


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class Stage34FixtureBundleTests(unittest.TestCase):
    def test_manifest_covers_required_dispositions_and_expected_match(self):
        manifest = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(manifest["all_expected_dispositions_match"])
        self.assertTrue(manifest["no_ambiguous_substitution"])
        cases = {row["case"]: row for row in manifest["fixtures"]}
        required = {
            "ok_live", "live_continuity_unproved_early",
            "capture_segment_missing", "capture_status_stale",
            "capture_not_running", "insufficient_windows",
            "unsupported_horizon", "symbol_not_captured", "unsupported_window",
        }
        self.assertTrue(required <= set(cases))
        for name, row in cases.items():
            fixture = _load(Path(row["fixture_file"]).name)
            response = fixture["response"]
            self.assertEqual(response["request"], fixture["request"], name)
            if name != "ok_live":
                self.assertIsNone(response["result"], name)
                self.assertIn(response["status"], {"refused", "insufficient"}, name)

    def test_live_ok_fixture_matches_typed_contract_and_versions(self):
        fixture = _load("ok_live.json")
        request = parse_request(json.dumps(fixture["request"]).encode())
        response = fixture["response"]
        self.assertEqual(fixture["http_status"], 200)
        self.assertEqual(response["status"], "ok")
        self.assertIsNone(response["reason"])
        self.assertEqual(response["request"], request.to_dict())
        self.assertEqual(response["operation"], "ofi_exceedance")
        validate_success("ofi_exceedance", response["result"])
        snapshot = response["snapshot"]
        coverage = response["coverage"]
        result = response["result"]
        self.assertTrue(snapshot["id"])
        self.assertIsInstance(snapshot["as_of_ms"], int)
        self.assertIsInstance(snapshot["anchor_update_id"], int)
        self.assertIsInstance(snapshot["read_at_ms"], int)
        self.assertTrue(coverage["live_eligible"])
        self.assertEqual(coverage["continuity"], "proven")
        self.assertEqual(coverage["continuity_policy"], "capture-continuity-v2")
        self.assertTrue(response["sources"])
        self.assertEqual(
            result["expires_at_ms"], snapshot["as_of_ms"] + request.horizon_ms)
        scope = json.loads((ARTIFACT / "scope.json").read_text(encoding="utf-8"))
        pilot = scope["approved_pilot"]
        self.assertEqual(response["method_version"], pilot["method_version"])
        self.assertEqual(response["policy_version"], pilot["policy_version"])
        self.assertEqual(
            coverage["continuity_policy"], pilot["continuity_policy"])
        self.assertEqual(scope["enabled_operations"], ["ofi_exceedance"])
        self.assertEqual(len(scope["not_enabled_operations"]), 20)

    def test_pinned_hermes_handler_proofs_and_validation(self):
        ok = _load("hermes_handler_ok.json")
        self.assertEqual(
            set(ok["registered_tools"]), {"market_read", "market_scenario"})
        output = ok["handler_output"]
        self.assertEqual(output["status"], "ok")
        self.assertIsNone(output["reason"])
        self.assertEqual(output["tool"], "market_scenario")
        self.assertFalse(output["historical"])
        self.assertEqual(output["delivery"]["label"], "current_at_delivery")
        self.assertEqual(
            output["request"]["target_price"], "61.11")
        refused = _load("hermes_handler_refusal_early.json")["handler_output"]
        self.assertEqual(refused["status"], "refused")
        self.assertIsNone(refused["result"])
        validation = json.loads(
            (FIXTURES / "validation.json").read_text(encoding="utf-8"))
        self.assertTrue(validation["all_boolean_checks_true"])
        self.assertTrue(validation["checks"]["no_compute_fallback"]["no_compute_reference"])
        self.assertEqual(validation["checks"]["no_compute_fallback"]["scanned_fixture_envelopes"], 12)


if __name__ == "__main__":
    unittest.main()
