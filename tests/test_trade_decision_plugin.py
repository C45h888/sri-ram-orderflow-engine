"""Plugin boundary tests for the shadow trade decision tool."""

from __future__ import annotations

import copy
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests import _trade_decision_fixtures as fx


class _FakeCtx:
    def __init__(self):
        self.tools: list[dict] = []

    def register_tool(self, **kwargs):
        self.tools.append(kwargs)
        return object()


def _ok_envelope(params, payload):
    namespace = params["namespace"]
    if namespace == "capture_segments":
        return {
            "tool": "ns.read", "status": "ok", "reason": None,
            "data": {
                "namespace": "capture_segments", "source": "postgres-durable",
                "symbol": params["symbol"], "venue": params["venue"],
                "limit": 1, "mode": "view", "offset": 0,
                "rows": [payload],
                "projection": {"complete": True},
            },
            "null_fields": [], "budget_receipt": {"truncated": False},
        }
    selected = {}
    for field in params.get("fields") or []:
        if field not in payload:
            return {
                "tool": "ns.read", "status": "error",
                "reason": f"key {field!r} not found at '<root>'",
                "data": {"namespace": namespace, "invalid_path": True},
                "null_fields": [], "budget_receipt": {},
            }
        selected[field] = payload[field]
    return {
        "tool": "ns.read", "status": "ok", "reason": None,
        "data": {
            "namespace": namespace, "source": "redis-live",
            "symbol": params["symbol"], "venue": params["venue"],
            "count": 5, "mode": "view", "age_ms": 10_000,
            "payload": selected,
            "projection": {"complete": True},
        },
        "null_fields": [], "budget_receipt": {"truncated": False},
    }


class PluginSchemaAndRegistrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plugin = fx.load_plugin()
        cls.ctx = _FakeCtx()
        cls.plugin.register(cls.ctx)

    def test_registers_one_closed_tool_in_the_trade_decision_toolset(self):
        self.assertEqual(len(self.ctx.tools), 1)
        tool = self.ctx.tools[0]
        self.assertEqual(tool["name"], "trade_decision_evaluate")
        self.assertEqual(tool["toolset"], "trade_decision")
        self.assertIn("MARKET_PROBE_URL", tool["requires_env"])
        self.assertFalse(tool["is_async"])

    def test_schema_arguments_are_exactly_the_three_closed_fields(self):
        schema = self.ctx.tools[0]["schema"]["parameters"]
        self.assertEqual(schema["type"], "object")
        self.assertIs(schema["additionalProperties"], False)
        self.assertEqual(set(schema["properties"]), {"symbol", "venue", "horizon"})
        self.assertEqual(set(schema["required"]), {"symbol", "venue", "horizon"})
        self.assertEqual(schema["properties"]["symbol"]["pattern"],
                         self.plugin.contracts.SYMBOL_PATTERN)
        self.assertEqual(tuple(schema["properties"]["venue"]["enum"]),
                         self.plugin.contracts.VENUES)
        self.assertEqual(tuple(schema["properties"]["horizon"]["enum"]),
                         self.plugin.contracts.HORIZONS)

    def test_schema_file_has_no_model_supplied_levels_or_flow_fields(self):
        payload = json.loads((fx.PLUGIN_DIR / "schemas.json").read_text())
        props = payload["tools"][0]["parameters"]["properties"]
        for forbidden in ("entry", "invalidation", "target", "price", "flow",
                          "direction", "score", "namespace", "fields", "path"):
            self.assertNotIn(forbidden, props)


class PluginBehaviourTests(unittest.TestCase):
    def setUp(self):
        self.plugin = fx.load_plugin()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env = patch.dict(os.environ, {"HERMES_HOME": self._tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.now_patch = patch.object(self.plugin, "_now_ms", return_value=fx.BASE_TS)
        self.now_patch.start()
        self.addCleanup(self.now_patch.stop)
        self.calls: list[dict] = []
        self.payloads = fx.payloads()

    def _install_fake_probe(self, payloads=None):
        payloads = payloads if payloads is not None else self.payloads

        def fake(params):
            self.calls.append(copy.deepcopy(params))
            return _ok_envelope(params, payloads[params["namespace"]])

        patcher = patch.object(self.plugin.evidence, "post_probe", side_effect=fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _call(self, args=None):
        args = args if args is not None else {
            "symbol": "SOLUSDT", "venue": "futures", "horizon": "15m",
        }
        text = self.plugin.handle(args)
        self.assertIsInstance(text, str)
        return json.loads(text), text

    def test_exactly_the_declared_reads_happen(self):
        self._install_fake_probe()
        env, _ = self._call()
        self.assertEqual(env["decision"], "TRADE")
        expected = self.plugin.evidence.build_read_plan(
            {"symbol": "SOLUSDT", "venue": "futures", "horizon": "15m"})
        self.assertEqual(len(self.calls), 17)
        self.assertEqual([call["namespace"] for call in self.calls],
                         [name for name, _ in expected])
        for actual, (_, planned) in zip(self.calls, expected):
            self.assertEqual(actual, planned)
            self.assertNotIn("namespace", {"fields"})
        for call in self.calls:
            if call["namespace"] == "capture_segments":
                self.assertEqual(call["count"], 1)
                self.assertNotIn("fields", call)
            else:
                self.assertEqual(call["mode"], "view")
                self.assertLessEqual(len(call["fields"]), 20)
                self.assertTrue(all(isinstance(f, str) for f in call["fields"]))
        technicals = next(c for c in self.calls if c["namespace"] == "substrate.technicals")
        self.assertFalse(any("horizons" in f for f in technicals["fields"]))

    def test_1h_horizon_requests_horizon_output_selector(self):
        self._install_fake_probe(fx.payloads(fx.BASE_TS, "1h"))
        env, _ = self._call({"symbol": "SOLUSDT", "venue": "futures", "horizon": "1h"})
        self.assertEqual(env["decision"], "TRADE")
        technicals = next(c for c in self.calls if c["namespace"] == "substrate.technicals")
        self.assertIn('horizons["1h"].output', technicals["fields"])

    def test_non_closed_arguments_are_rejected_without_probe_calls(self):
        self._install_fake_probe()
        bad_args = [
            None,
            "SOLUSDT",
            {"symbol": "SOLUSDT", "venue": "futures"},
            {"symbol": "SOLUSDT", "venue": "futures", "horizon": "15m", "entry": 1.0},
            {"symbol": "solusdt", "venue": "futures", "horizon": "15m"},
            {"symbol": "SOLUSDT", "venue": "perps", "horizon": "15m"},
            {"symbol": "SOLUSDT", "venue": "futures", "horizon": "30m"},
            {"symbol": True, "venue": "futures", "horizon": "15m"},
        ]
        for args in bad_args:
            with self.subTest(args=args):
                env = json.loads(self.plugin.handle(args))
                self.assertEqual(env["decision"], "NO_TRADE")
                self.assertEqual(env["reason_codes"], ["INVALID_ARGUMENTS"])
                self.assertIsNone(env["snapshot_id"])
        self.assertEqual(self.calls, [])
        self.assertFalse((Path(self._tmp.name) / "trade-journal").exists())

    def test_probe_down_is_typed_no_trade(self):
        def down(_params):
            raise self.plugin.evidence.EvidenceError("EVIDENCE_UNAVAILABLE", "probe unreachable")

        patcher = patch.object(self.plugin.evidence, "post_probe", side_effect=down)
        patcher.start()
        self.addCleanup(patcher.stop)
        env, _ = self._call()
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertEqual(env["reason_codes"], ["EVIDENCE_UNAVAILABLE"])
        self.assertEqual(len(env["evidence_gaps"]), 17)
        gate = {g["gate"]: g for g in env["gate_results"]}
        self.assertEqual(gate["DATA_ADMISSION"]["status"], "FAIL")

    def test_empty_namespace_is_typed_no_trade(self):
        self._install_fake_probe()
        original = self.plugin.evidence.post_probe

        def empty(params):
            if params["namespace"] == "analysis.demand":
                return {
                    "tool": "ns.read", "status": "empty",
                    "reason": "the namespace is declared but holds nothing for this identity",
                    "data": {"namespace": "analysis.demand"},
                    "null_fields": [], "budget_receipt": {},
                }
            return original(params)

        with patch.object(self.plugin.evidence, "post_probe", side_effect=empty):
            env, _ = self._call()
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertEqual(env["reason_codes"], ["EVIDENCE_EMPTY"])

    def test_unresolved_selector_is_typed_no_trade(self):
        payloads = fx.payloads()
        del payloads["substrate.anchors"]["output.tick_size"]
        self._install_fake_probe(payloads)
        env, _ = self._call()
        self.assertEqual(env["decision"], "NO_TRADE")
        self.assertEqual(env["reason_codes"], ["EVIDENCE_UNRESOLVED_SELECTOR"])

    def test_journal_append_day_file_permissions_and_deterministic_id(self):
        self._install_fake_probe()
        env1, text1 = self._call()
        env2, text2 = self._call()
        self.assertEqual(env1["decision"], "TRADE")
        self.assertEqual(text1, text2)
        self.assertEqual(env1["decision_id"], env2["decision_id"])
        journal_dir = Path(self._tmp.name) / "trade-journal"
        self.assertTrue(journal_dir.is_dir())
        self.assertEqual(stat.S_IMODE(journal_dir.stat().st_mode), 0o700)
        files = list(journal_dir.glob("decisions-*.jsonl"))
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].name, "decisions-2023-11-14.jsonl")
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        lines = files[0].read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertLessEqual(len(line.encode("utf-8")) + 1, 64 * 1024)
            record = json.loads(line)
            self.assertEqual(record["decision_id"], env1["decision_id"])
            self.assertEqual(record["snapshot_id"], env1["snapshot_id"])
            self.assertEqual(record["mode"], "shadow")
            self.assertIsNone(record["execution_price"])
            self.assertIsNone(record["exit_price"])
            self.assertIsNone(record["exit_reason"])
            self.assertIsNone(record["rule_violations"])
            self.assertIsNone(record["notes"])
            for key in ("invalidation", "target", "signal_expiry", "tick_version"):
                self.assertIn(key, record)

    def test_response_size_cap(self):
        self._install_fake_probe()
        _, text = self._call()
        self.assertLessEqual(len(text.encode("utf-8")), self.plugin.MAX_RESPONSE_BYTES)
        # Even a wide failure envelope stays inside the cap.
        down_env = self.plugin._failure_envelope(
            {"symbol": "SOLUSDT", "venue": "futures", "horizon": "15m"},
            fx.BASE_TS, "EVIDENCE_UNAVAILABLE",
            evidence_gaps=[
                {"source": name, "reason": "EVIDENCE_UNAVAILABLE", "detail": "x" * 120}
                for name in self.plugin.contracts.SOURCE_ORDER
            ],
        )
        self.assertLessEqual(len(self.plugin._encode(down_env).encode("utf-8")),
                             self.plugin.MAX_RESPONSE_BYTES)

    def test_oversize_and_malformed_probe_replies_are_typed(self):
        for code, reply in (
            ("EVIDENCE_OVERSIZE", self.plugin.evidence.EvidenceError("EVIDENCE_OVERSIZE", "too big")),
            ("EVIDENCE_MALFORMED", ["not", "an", "envelope"]),
        ):
            with self.subTest(code=code):
                def fake(_params, reply=reply):
                    if isinstance(reply, Exception):
                        raise reply
                    return reply
                with patch.object(self.plugin.evidence, "post_probe", side_effect=fake):
                    env, _ = self._call()
                self.assertEqual(env["decision"], "NO_TRADE")
                self.assertEqual(env["reason_codes"], [code])

    def test_reentry_veto_reads_todays_journal(self):
        first = fx.payloads(fx.BASE_TS)
        second = fx.payloads(fx.BASE_TS + 60_000)
        active = {"payloads": first}

        def fake(params):
            return _ok_envelope(params, active["payloads"][params["namespace"]])

        with patch.object(self.plugin.evidence, "post_probe", side_effect=fake):
            env1, _ = self._call()
            self.assertEqual(env1["decision"], "TRADE")
            active["payloads"] = second
            with patch.object(self.plugin, "_now_ms", return_value=fx.BASE_TS + 60_000):
                env2, _ = self._call()
        self.assertEqual(env2["decision"], "NO_TRADE")
        self.assertEqual(env2["vetoes"], ["REENTRY_COOLDOWN"])
        self.assertEqual(env2["reason_codes"], ["VETOED"])
        files = list((Path(self._tmp.name) / "trade-journal").glob("decisions-*.jsonl"))
        self.assertEqual(len(files), 1)
        lines = [json.loads(line) for line in files[0].read_text().splitlines()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["decision_id"], env1["decision_id"])
        self.assertEqual(lines[1]["decision_id"], env2["decision_id"])
        self.assertEqual(lines[1]["vetoes"], ["REENTRY_COOLDOWN"])

    def test_yesterday_journal_is_not_read_for_reentry(self):
        self._install_fake_probe()
        previous_day = fx.BASE_TS - 24 * 3600 * 1000
        path = self.plugin.journal.day_file(previous_day)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        old_record = {
            "decision_id": "old0000000000000",
            "timestamp": previous_day,
            "symbol": "SOLUSDT", "venue": "futures",
            "snapshot_id": "old-snapshot",
            "setup": "PULLBACK", "direction": "LONG",
            "gate_results": [
                {"gate": name, "status": "PASS", "reason_code": None}
                for name in self.plugin.contracts.GATE_NAMES
            ],
            "vetoes": [],
            "mode": "shadow",
        }
        path.write_text(json.dumps(old_record) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
        env, _ = self._call()
        self.assertEqual(env["decision"], "TRADE")
        self.assertEqual(env["vetoes"], [])


if __name__ == "__main__":
    unittest.main()
