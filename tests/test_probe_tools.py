"""Probe tool tests — one tool, no live Redis or Postgres.

The probe is the only process that will hold data credentials, so its
contract is tested against a fake store: envelope shape, refusal semantics,
projection bounds, and the rule that a tool failure is an envelope rather
than an exception.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from typing import Any

from market_service.runtime import history, probe, surface

ENVELOPE_KEYS = {"tool", "status", "reason", "data", "null_fields", "budget_receipt"}


class FakeStore:
    """Minimal stand-in for RedisRuntimeStore.read()."""

    def __init__(self, payloads: dict[str, Any] | None = None,
                 fail: set[str] | None = None,
                 lengths: dict[str, int] | None = None) -> None:
        self.payloads = payloads or {}
        self.fail = fail or set()
        self.lengths = lengths or {}
        self.calls: list[tuple[str, dict[str, Any], Any]] = []

    async def read(self, namespace: str, *, ids: dict[str, Any],
                   count: int | None = None, **_: Any) -> Any:
        self.calls.append((namespace, dict(ids), count))
        if namespace in self.fail:
            raise RuntimeError("plane unavailable")
        return self.payloads.get(namespace)

    async def read_stream_length(self, namespace: str, *,
                                 ids: dict[str, Any]) -> int:
        if namespace in self.fail:
            raise RuntimeError("plane unavailable")
        if namespace in self.lengths:
            return self.lengths[namespace]
        value = self.payloads.get(namespace)
        return len(value) if isinstance(value, list) else 0

    async def close(self) -> None:
        return None


PAYLOADS: dict[str, Any] = {
    "substrate.tape": {
        "symbol": "SOLUSDT", "substrate": "tape", "computed_at_ms": 1_700_000_000_000,
        "regime": "balanced", "cvd_1m": 12_345.5, "nested": {"a": 1, "b": {"c": 2}},
        "trades": [{"p": 1}, {"p": 2}, {"p": 3}],
    },
    "raw.stream": [{"observed_at_ms": 1_700_000_000_000, "price": 101.5}],
}


def run(coro):
    return asyncio.run(coro)


def assert_envelope(case: unittest.TestCase, envelope: dict[str, Any]) -> None:
    case.assertEqual(set(envelope), ENVELOPE_KEYS)
    case.assertIn(envelope["status"], {"ok", "empty", "refused", "error"})
    json.dumps(envelope)  # strictly serializable


class RedisReadTests(unittest.TestCase):
    def test_readable_namespace_returns_payload_and_age(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate.tape", "symbol": "solusdt"},
            store=FakeStore(PAYLOADS)))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["namespace"], "substrate.tape")
        self.assertEqual(envelope["data"]["symbol"], "SOLUSDT")
        self.assertEqual(envelope["data"]["source"], "redis-live")
        self.assertIn("regime", envelope["data"]["payload"])
        self.assertIsNotNone(envelope["data"]["age_ms"])

    def test_interpretation_is_refused(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "inference.latest", "symbol": "SOLUSDT"},
            store=FakeStore(PAYLOADS)))
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("OOAgent", envelope["reason"])

    def test_raw_stream_is_readable_and_bounded(self):
        store = FakeStore(PAYLOADS)
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "raw.stream", "symbol": "SOLUSDT", "count": 9999},
            store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(store.calls[0][2], probe.MAX_COUNT)

    def test_closed_namespace_is_refused_with_the_reason(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "governance.latest", "symbol": "SOLUSDT"},
            store=FakeStore()))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("Governance", envelope["reason"])
        self.assertTrue(envelope["data"]["refused"])

    def test_unknown_namespace_is_refused(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "market.wall_history", "symbol": "SOLUSDT"},
            store=FakeStore()))
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("no such namespace", envelope["reason"])

    def test_missing_namespace_is_an_error_envelope(self):
        envelope = run(probe.dispatch("ns.read", {"symbol": "SOLUSDT"},
                                      store=FakeStore()))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("namespace", envelope["reason"])

    def test_namespace_with_no_data_is_empty_not_error(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "analysis.stage", "symbol": "SOLUSDT"},
            store=FakeStore()))
        self.assertEqual(envelope["status"], "empty")
        self.assertIsNone(envelope["data"]["payload"])

    def test_a_store_failure_becomes_an_error_envelope(self):
        class Exploding:
            async def read(self, *_a, **_k):
                raise RuntimeError("redis down")

        envelope = run(probe.dispatch("ns.read",
                                      {"namespace": "substrate.tape",
                                       "symbol": "SOLUSDT"},
                                      store=Exploding()))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "error")
        self.assertIn("redis down", envelope["reason"])


class SurfaceReadTests(unittest.TestCase):
    def test_surface_namespace_is_gone(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "__surface__"}, store=FakeStore()))
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("no such namespace", envelope["reason"])

    def test_surface_envelope_still_declares_operator_surface(self):
        envelope = probe.surface_envelope()
        assert_envelope(self, envelope)
        data = envelope["data"]
        self.assertIn("substrate.tape", data["redis"]["readable"])
        self.assertIn("inference.latest", data["redis"]["closed"])
        self.assertEqual(data["unclassified"], [])


class PostgresReadTests(unittest.TestCase):
    def test_series_rows_are_projected_to_scalars(self):
        rows = [{
            "run_id": "r-1", "status": "validated",
            "generated_at": "2026-01-01T00:00:00",
            "answer": {"headline": "up", "detail": {"n": 2}},
        }]

        async def fake(*_a, **_k):
            return rows

        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "evidence", "symbol": "SOLUSDT"},
            history_fetch=fake))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["source"], "postgres-durable")
        self.assertEqual(envelope["data"]["rows"][0]["answer.headline"], "up")
        self.assertTrue(envelope["data"]["projection"]["complete"])

    def test_series_rows_mark_omissions_and_keep_top_level_columns(self):
        row = {
            "id": 1, "symbol": "SOLUSDT", "substrate": "tape", "status": "ok",
            "observed_at": "t", "computed_at": "t", "trigger": "trig",
            "freshness": "fresh", "missing_inputs": [],
            "payload": {f"k{i}": i for i in range(60)},
            "schema_version": 1, "created_at": "t",
        }

        async def fake(*_a, **_k):
            return [row]

        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate", "symbol": "SOLUSDT",
                        "substrate": "tape"},
            history_fetch=fake))
        assert_envelope(self, envelope)
        projected = envelope["data"]["rows"][0]
        self.assertIn("schema_version", projected)
        self.assertIn("created_at", projected)
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertGreater(projection["omitted_count"], 0)
        self.assertTrue(any(
            path.startswith("rows[0].payload.") for path in projection["omitted"]))

    def test_the_retired_runs_series_is_refused_with_its_declared_reason(self):
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "runs", "symbol": "SOLUSDT"}))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "refused")
        self.assertIn("inference cycle", envelope["reason"])
        self.assertIn("OOAgent", envelope["reason"])

    def test_unavailable_history_is_an_error_envelope(self):
        async def boom(*_a, **_k):
            raise history.HistoryUnavailable("READER_DATABASE_URL is not set")

        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "evidence", "symbol": "SOLUSDT"},
            history_fetch=boom))
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "error")
        self.assertIn("READER_DATABASE_URL", envelope["reason"])

    def test_substrate_series_passes_the_worker_name(self):
        seen: dict = {}

        async def fake(_series, _symbol, **kwargs):
            seen.update(kwargs)
            return []

        run(probe.dispatch(
            "ns.read", {"namespace": "substrate", "symbol": "SOLUSDT",
                        "substrate": "tape"},
            history_fetch=fake))
        self.assertEqual(seen["substrate"], "tape")


class DispatchTests(unittest.TestCase):
    def test_unknown_tool_is_an_envelope(self):
        envelope = run(probe.dispatch("market.nope"))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("unknown tool", envelope["reason"])

    def test_probe_serves_internal_ns_read_and_model_schema_is_market_read(self):
        self.assertEqual(probe.TOOL_NAMES, ("ns.read",))
        tools = surface.tool_schemas()
        self.assertEqual([t["name"] for t in tools], ["market.read"])
        self.assertEqual(tools[0]["exposed"], "market_read")


class HistoryModuleTests(unittest.TestCase):
    def test_limit_is_clamped(self):
        self.assertEqual(history.clamp_limit(0), 1)
        self.assertEqual(history.clamp_limit(9999), history.MAX_ROWS)
        self.assertEqual(history.clamp_limit("nope"), history.DEFAULT_ROWS)

    def test_reader_url_never_falls_back_to_the_writer_url(self):
        old_r = os.environ.pop("READER_DATABASE_URL", None)
        old_d = os.environ.get("DATABASE_URL")
        os.environ["DATABASE_URL"] = "postgresql://admin:secret@postgres/db"
        try:
            with self.assertRaises(history.HistoryUnavailable):
                history.reader_url()
        finally:
            os.environ.pop("DATABASE_URL", None)
            if old_d is not None:
                os.environ["DATABASE_URL"] = old_d
            if old_r is not None:
                os.environ["READER_DATABASE_URL"] = old_r

    def test_unknown_series_is_rejected_before_connecting(self):
        with self.assertRaises(ValueError):
            asyncio.run(history.fetch("nope", "SOLUSDT", url="postgresql://x/y"))

    def test_retired_runs_series_is_rejected_before_connecting(self):
        with self.assertRaises(ValueError):
            asyncio.run(history.fetch("runs", "SOLUSDT", url="postgresql://x/y"))

    def test_offset_is_clamped_non_negative_and_bounded(self):
        self.assertEqual(history.clamp_offset(-5), 0)
        self.assertEqual(history.clamp_offset("nope"), 0)
        self.assertEqual(history.clamp_offset(999_999), history.MAX_OFFSET)
        self.assertEqual(history.clamp_offset("7"), 7)


class ProjectionTests(unittest.TestCase):
    def test_scalars_caps_lists_and_depth(self):
        projected = probe.scalars({"a": 1, "b": [1, 2, 3], "c": {"d": {"e": {"f": 1}}}})
        self.assertEqual(projected["a"], 1)
        self.assertEqual(projected["b"], "[3 items]")
        self.assertEqual(projected["c.d.e"], "{…}")

    def test_scalars_caps_field_count(self):
        self.assertLessEqual(len(probe.scalars({f"k{i}": i for i in range(100)})), 24)

    def test_scalars_truncates_long_strings(self):
        value = probe.scalars({"blob": "x" * 500})["blob"]
        self.assertLessEqual(len(value), 120)
        self.assertTrue(value.endswith("…"))

    def test_project_preserves_empty_dicts(self):
        view, omitted = probe.project({"a": {}, "nested": {"empty": {}}, "b": 1})
        self.assertEqual(view["a"], "{}")
        self.assertEqual(view["nested.empty"], "{}")
        self.assertEqual(view["b"], 1)
        self.assertEqual(omitted, [])

    def test_project_omits_exact_unseen_paths(self):
        view, omitted = probe.project(
            {"top": 1, "out": {"a": 1, "b": 2, "c": 3}, "later": 2},
            max_fields=3, depth=3)
        self.assertEqual(view, {"top": 1, "later": 2, "out.a": 1})
        self.assertEqual(omitted, ["out.b", "out.c"])
        self.assertNotIn("out", omitted)

    def test_project_prioritizes_output_over_trigger_metadata(self):
        payload = {
            "schema_version": 2, "status": "healthy",
            "trigger": {"predicates": {f"large_print:{i}": {"id": i, "qty": 60.0}
                                       for i in range(30)}},
            "freshness": {"window_minutes": 15},
            "output": {
                "tiered_large_flow": {"flow_5min": {"large_buy_usd": 1.0}},
                "seller_aggression": {"classification": "MEDIUM"},
                "large_prints": [{"id": 1, "qty": 60.0}],
            },
        }
        view, omitted = probe.project(payload, max_fields=12, depth=3)
        self.assertIn("output.tiered_large_flow.flow_5min.large_buy_usd", view)
        self.assertTrue(any(k.startswith("output.") for k in view))
        self.assertTrue(any(path.startswith("trigger.") for path in omitted))

    def test_project_can_bound_serialized_size(self):
        view, omitted = probe.project(
            {"a": "x" * 120, "b": "y" * 120, "c": "z" * 120},
            max_fields=48, max_chars=300)
        self.assertGreater(len(omitted), 0)
        self.assertLessEqual(len(json.dumps(view)), 400)

    def test_project_omitted_paths_round_trip_through_path_parser(self):
        payload = {"trigger": {"predicates": {
            "ladder_shift@-4.9": {"from": 1, "to": 2},
            "bucket.53.9": {"from": 3},
        }}}
        view, omitted = probe.project(payload, max_fields=1, depth=3)
        self.assertTrue(omitted)
        for path in omitted:
            tokens = probe._parse_path(path)
            probe._resolve_path(payload, tokens)
        self.assertTrue(any(p.startswith('trigger.predicates["bucket.53.9"]') for p in omitted))


class CliAliasTests(unittest.TestCase):
    def test_short_alias_parses(self):
        from market_service.commands import probe_cli

        args = probe_cli.build_parser().parse_args(
            ["read", "--namespace", "substrate.tape", "--symbol", "SOLUSDT"])
        self.assertEqual(args.tool, "read")

    def test_short_alias_dispatches_to_ns_read(self):
        import contextlib
        import io
        from market_service.commands import probe_cli

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = probe_cli.main(["read"])
        self.assertEqual(code, 1)
        envelope = json.loads(out.getvalue())
        self.assertEqual(envelope["status"], "error")
        self.assertIn("namespace", envelope["reason"])

    def test_limit_is_a_deprecated_alias_for_count(self):
        from market_service.commands import probe_cli

        args = probe_cli.build_parser().parse_args(
            ["read", "--namespace", "substrate.tape", "--limit", "7"])
        self.assertEqual(probe_cli._params(args)["count"], 7)

    def test_list_is_a_command(self):
        from market_service.commands import probe_cli

        self.assertEqual(probe_cli.main(["list"]), 0)


class ViewModeTests(unittest.TestCase):
    """A read must be citable, not a 123k blob that collapses to a preview."""

    def test_dict_payload_is_projected_by_default(self):
        store = FakeStore({"substrate.tape": {
            "status": "ok", "deep": {"a": {"b": {"c": 1}}}, "late": 7,
        }})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate.tape", "symbol": "SOLUSDT"},
            store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["mode"], "view")
        self.assertEqual(envelope["data"]["payload"]["deep.a.b.c"], 1)
        # a scalar AFTER a nested record must still be in frame
        self.assertEqual(envelope["data"]["payload"]["late"], 7)
        self.assertTrue(envelope["data"]["projection"]["complete"])

    def test_full_mode_returns_the_payload_whole(self):
        store = FakeStore({"substrate.tape": {"status": "ok"}})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate.tape", "symbol": "SOLUSDT",
                        "mode": "full"},
            store=store))
        self.assertEqual(envelope["data"]["mode"], "full")
        self.assertEqual(envelope["data"]["payload"]["status"], "ok")
        self.assertTrue(envelope["data"]["projection"]["complete"])

    def test_full_mode_truncation_keeps_projection_marker(self):
        store = FakeStore({"substrate.tape": {
            "status": "ok", "blob": "y" * 12_000,
        }})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate.tape", "symbol": "SOLUSDT",
                        "mode": "full"},
            store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertTrue(envelope["budget_receipt"]["truncated"])
        self.assertTrue(envelope["data"].get("_truncated"))
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertIn("__envelope__", projection["omitted"])

    def test_wide_view_is_bounded_without_losing_projection(self):
        payload = {f"field_{i:03d}": "x" * 120 for i in range(100)}
        store = FakeStore({"substrate.tape": payload})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate.tape", "symbol": "SOLUSDT"},
            store=store))
        self.assertEqual(envelope["status"], "ok")
        self.assertFalse(envelope["budget_receipt"]["truncated"])
        self.assertNotIn("_truncated", envelope["data"])
        self.assertLessEqual(len(envelope["data"]["payload"]), 48)
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertGreater(projection["omitted_count"], 0)

    def test_empty_nested_dicts_are_visible_in_view(self):
        store = FakeStore({"substrate.tape": {
            "status": "ok", "empty": {}, "nested": {"e": {}}, "late": 1,
        }})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "substrate.tape", "symbol": "SOLUSDT"},
            store=store))
        payload = envelope["data"]["payload"]
        self.assertEqual(payload["empty"], "{}")
        self.assertEqual(payload["nested.e"], "{}")
        self.assertTrue(envelope["data"]["projection"]["complete"])

    def test_stream_marks_entries_beyond_count_and_ledger_cap(self):
        store = FakeStore({"raw.stream": [{"i": i} for i in range(45)]})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "raw.stream", "symbol": "SOLUSDT",
                        "count": 45},
            store=store))
        self.assertEqual(len(envelope["data"]["payload"]), 30)
        self.assertFalse(envelope["budget_receipt"]["truncated"])
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertEqual(projection["omitted_count"], 15)
        self.assertIn("[30]", projection["omitted"])

    def test_stream_entries_are_projected_per_entry(self):
        store = FakeStore({"raw.stream": [
            {"observed_at_ms": 1, "trades_normalized": [{"p": 1}]},
            {"observed_at_ms": 2, "trades_normalized": [{"p": 2}]},
        ]})
        envelope = run(probe.dispatch(
            "ns.read", {"namespace": "raw.stream", "symbol": "SOLUSDT", "count": 2},
            store=store))
        payload = envelope["data"]["payload"]
        self.assertEqual(len(payload), 2)
        self.assertEqual(payload[0]["trades_normalized"], "[1 items]")


class DeepReadContractTests(unittest.TestCase):
    """Manifest, path drill-down, pagination and honest completeness."""

    def setUp(self):
        self.payload = {
            "status": "ok",
            "computed_at_ms": 1_700_000_000_000,
            "futures": {
                "order_book": {
                    "bids": [[100.0, 2.0], [99.9, 3.0], [99.8, 4.0]],
                    "asks": [[100.1, 1.0]],
                },
                "trades_raw": [{"p": 1, "q": 2}, {"p": 3, "q": 4}],
            },
            "output": {
                "buckets": {
                    "53.9": {"buy": 1, "sell": 2},
                    "54.0": {"buy": 3, "sell": 4},
                },
                "large_prints": [{"id": i, "qty": i * 10} for i in range(30)],
            },
            "horizons": {"1h": {"fold": {"segments": [{"i": i} for i in range(4)]}}},
        }
        self.store = FakeStore({"raw.latest": self.payload})

    def dispatch(self, params, store=None):
        return run(probe.dispatch(
            "ns.read", {"namespace": "raw.latest", "symbol": "SOLUSDT", **params},
            store=store or self.store))

    def test_view_reports_withheld_arrays_as_incomplete(self):
        envelope = self.dispatch({})
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertIn("output.large_prints", projection["withheld_arrays"])
        self.assertIn("futures.order_book.bids", projection["withheld_arrays"])
        self.assertEqual(
            envelope["data"]["payload"]["output.large_prints"], "[30 items]")

    def test_manifest_lists_children_with_canonical_paths(self):
        envelope = self.dispatch({"mode": "manifest"})
        manifest = envelope["data"]["manifest"]
        self.assertEqual(manifest["path"], "")
        self.assertEqual(manifest["kind"], "dict")
        paths = {child["path"]: child for child in manifest["children"]}
        self.assertIn("futures", paths)
        self.assertEqual(paths["futures"]["kind"], "dict")
        # drill into order_book to see list descriptors
        envelope = self.dispatch(
            {"mode": "manifest", "path": "futures.order_book"})
        children = {c["path"]: c for c in envelope["data"]["manifest"]["children"]}
        bids = children["futures.order_book.bids"]
        self.assertEqual(bids["kind"], "list")
        self.assertEqual(bids["length"], 3)

    def test_manifest_quotes_keys_containing_dots(self):
        envelope = self.dispatch(
            {"mode": "manifest", "path": "output.buckets"})
        paths = {c["path"] for c in envelope["data"]["manifest"]["children"]}
        self.assertIn('output.buckets["53.9"]', paths)
        self.assertIn('output.buckets["54.0"]', paths)

    def test_manifest_pagination_reports_slice(self):
        envelope = self.dispatch(
            {"mode": "manifest", "path": "output.buckets",
             "offset": 1, "count": 1})
        data = envelope["data"]
        self.assertEqual(len(data["manifest"]["children"]), 1)
        self.assertEqual(data["manifest"]["children"][0]["path"],
                         'output.buckets["54.0"]')
        self.assertEqual(data["slice"]["offset"], 1)
        self.assertEqual(data["slice"]["returned"], 1)
        self.assertFalse(data["slice"]["has_more"])

    def test_path_reads_scalar_branch(self):
        envelope = self.dispatch({"path": 'output.buckets["53.9"].buy'})
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["payload"], 1)
        self.assertEqual(envelope["data"]["path"], 'output.buckets["53.9"].buy')
        self.assertTrue(envelope["data"]["projection"]["complete"])

    def test_path_reads_exact_list_slice_with_pagination(self):
        envelope = self.dispatch(
            {"path": "output.large_prints", "offset": 10, "count": 5})
        data = envelope["data"]
        self.assertEqual([item["id"] for item in data["payload"]],
                         list(range(10, 15)))
        self.assertEqual(data["slice"]["total"], 30)
        self.assertEqual(data["slice"]["offset"], 10)
        self.assertEqual(data["slice"]["returned"], 5)
        self.assertTrue(data["slice"]["has_more"])
        self.assertEqual(data["slice"]["next_offset"], 15)

    def test_path_index_access(self):
        envelope = self.dispatch(
            {"path": "futures.order_book.asks[0][1]"})
        self.assertEqual(envelope["data"]["payload"], 1.0)

    def test_path_reads_dotted_key_with_bracket_syntax(self):
        envelope = self.dispatch({"path": 'output.buckets["53.9"]'})
        self.assertEqual(envelope["data"]["payload"], {"buy": 1, "sell": 2})

    def test_missing_path_is_an_error_envelope_with_available_keys(self):
        envelope = self.dispatch({"path": "output.missing"})
        assert_envelope(self, envelope)
        self.assertEqual(envelope["status"], "error")
        self.assertTrue(envelope["data"]["invalid_path"])
        self.assertIn("available:", envelope["reason"])

    def test_out_of_range_index_is_an_error(self):
        envelope = self.dispatch({"path": "futures.order_book.bids[99]"})
        self.assertEqual(envelope["status"], "error")
        self.assertIn("out of range", envelope["reason"])

    def test_unknown_mode_is_an_error(self):
        envelope = self.dispatch({"mode": "nope"})
        self.assertEqual(envelope["status"], "error")
        self.assertIn("unknown mode", envelope["reason"])

    def test_path_list_page_shrinks_to_stay_inside_envelope(self):
        big = {"rows": [{"blob": "x" * 900} for _ in range(20)]}
        store = FakeStore({"raw.latest": big})
        envelope = self.dispatch(
            {"path": "rows", "count": 20}, store=store)
        self.assertEqual(envelope["status"], "ok")
        self.assertFalse(envelope["budget_receipt"]["truncated"])
        self.assertNotIn("_truncated", envelope["data"])
        data = envelope["data"]
        self.assertLess(len(data["payload"]), 20)
        self.assertTrue(data["slice"]["has_more"])
        self.assertIsNotNone(data["slice"]["next_offset"])

    def test_oversized_dict_path_falls_back_to_bounded_view_with_hint(self):
        big = {"big": {f"field_{i:03d}": "x" * 200 for i in range(80)}}
        store = FakeStore({"raw.latest": big})
        envelope = self.dispatch({"path": "big"}, store=store)
        self.assertEqual(envelope["status"], "ok")
        data = envelope["data"]
        self.assertIn("hint", data)
        self.assertFalse(data["projection"]["complete"])
        self.assertGreater(data["projection"]["omitted_count"]
                           + data["projection"]["withheld_arrays_count"], 0)


class StreamDeepReadTests(unittest.TestCase):
    def setUp(self):
        self.store = FakeStore({
            "raw.stream": [
                {"i": i, "nested": {"v": i}, "arr": [1, 2]}
                for i in range(20)
            ],
        })

    def dispatch(self, params):
        return run(probe.dispatch(
            "ns.read", {"namespace": "raw.stream", "symbol": "SOLUSDT", **params},
            store=self.store))

    def test_offset_pages_entries(self):
        envelope = self.dispatch({"offset": 5, "count": 2})
        data = envelope["data"]
        self.assertEqual([e["i"] for e in data["payload"]], [5, 6])
        self.assertEqual(data["slice"]["offset"], 5)
        self.assertEqual(data["slice"]["returned"], 2)
        self.assertTrue(data["slice"]["has_more"])
        self.assertEqual(data["slice"]["next_offset"], 7)

    def test_manifest_offset_paths_are_absolute(self):
        envelope = self.dispatch({"mode": "manifest", "offset": 5, "count": 2})
        children = envelope["data"]["manifest"]["children"]
        self.assertEqual([c["path"] for c in children], ["[5]", "[6]"])
        self.assertTrue(envelope["data"]["slice"]["has_more"])

    def test_path_index_is_absolute_over_stream_entries(self):
        envelope = self.dispatch({"path": "[7].nested"})
        self.assertEqual(envelope["data"]["payload"], {"v": 7})


class SeriesDeepReadTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            {"id": i,
             "payload": {"output": {"prints": [{"n": j} for j in range(4)]},
                         "status": "ok"},
             "computed_at": "t"}
            for i in range(10)
        ]

    async def fake(self, name, symbol, **kwargs):
        offset = kwargs.get("offset", 0)
        limit = kwargs.get("limit", 10)
        return self.rows[offset:offset + limit]

    def dispatch(self, params):
        return run(probe.dispatch(
            "ns.read",
            {"namespace": "substrate", "substrate": "tape",
             "symbol": "SOLUSDT", **params},
            history_fetch=self.fake))

    def test_offset_is_passed_to_history_and_slice_reports_page(self):
        envelope = self.dispatch({"offset": 2, "count": 2})
        data = envelope["data"]
        self.assertEqual([row["id"] for row in data["rows"]], [2, 3])
        self.assertEqual(data["slice"]["offset"], 2)
        self.assertTrue(data["slice"]["has_more"])
        self.assertEqual(data["slice"]["next_offset"], 4)

    def test_manifest_rows_lists_absolute_indices(self):
        envelope = self.dispatch(
            {"mode": "manifest", "offset": 2, "count": 2})
        children = envelope["data"]["manifest"]["children"]
        self.assertEqual([c["path"] for c in children], ["rows[2]", "rows[3]"])
        self.assertTrue(envelope["data"]["slice"]["has_more"])

    def test_path_reads_row_branch_and_pages_inner_list(self):
        envelope = self.dispatch(
            {"path": "rows[1].payload.output.prints", "offset": 1, "count": 2})
        data = envelope["data"]
        self.assertEqual(data["payload"], [{"n": 1}, {"n": 2}])
        self.assertEqual(data["path"], "rows[1].payload.output.prints")
        self.assertEqual(data["slice"]["total"], 4)
        self.assertTrue(data["slice"]["has_more"])
        self.assertEqual(data["slice"]["next_offset"], 3)

    def test_manifest_on_row_payload(self):
        envelope = self.dispatch(
            {"mode": "manifest", "path": "rows[1].payload"})
        manifest = envelope["data"]["manifest"]
        self.assertEqual(manifest["path"], "rows[1].payload")
        paths = {c["path"] for c in manifest["children"]}
        self.assertIn("rows[1].payload.status", paths)


class CliDeepReadTests(unittest.TestCase):
    def test_deep_flags_parse_and_reach_params(self):
        from market_service.commands import probe_cli

        args = probe_cli.build_parser().parse_args([
            "read", "--namespace", "raw.latest", "--mode", "manifest",
            "--path", "futures.order_book", "--offset", "2", "--count", "3",
        ])
        params = probe_cli._params(args)
        self.assertEqual(params["mode"], "manifest")
        self.assertEqual(params["path"], "futures.order_book")
        self.assertEqual(params["offset"], 2)
        self.assertEqual(params["count"], 3)

    def test_fields_and_describe_flags_parse_and_reach_params(self):
        from market_service.commands import probe_cli

        args = probe_cli.build_parser().parse_args([
            "read", "--namespace", "raw.latest", "--mode", "describe",
            "--fields", "output.a", "output.b",
        ])
        params = probe_cli._params(args)
        self.assertEqual(params["mode"], "describe")
        self.assertEqual(params["fields"], ["output.a", "output.b"])


class PaginationCeilingTests(unittest.TestCase):
    """The offset ceiling must terminate paging, never loop on next_offset."""

    def test_stream_offset_ceiling_stops_with_capped_flag(self):
        store = FakeStore(
            {"raw.stream": [{"i": i} for i in range(500)]},
            lengths={"raw.stream": 500},
        )
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT",
             "offset": 200, "count": 50},
            store=store))
        data = envelope["data"]
        self.assertEqual(len(data["payload"]), 30)
        self.assertFalse(data["slice"]["has_more"])
        self.assertIsNone(data["slice"]["next_offset"])
        self.assertTrue(data["slice"]["capped"])
        self.assertEqual(data["slice"]["total"], 500)
        # Stream view cap omits absolute indices, not page-relative ones.
        self.assertIn("[230]", data["projection"]["omitted"])
        self.assertIn("[249]", data["projection"]["omitted"])

    def test_stream_paging_walk_terminates(self):
        store = FakeStore(
            {"raw.stream": [{"i": i} for i in range(500)]},
            lengths={"raw.stream": 500},
        )
        seen: list[int] = []
        offset = 0
        for _ in range(20):
            envelope = run(probe.dispatch(
                "ns.read",
                {"namespace": "raw.stream", "symbol": "SOLUSDT",
                 "offset": offset, "count": 20},
                store=store))
            data = envelope["data"]
            self.assertNotIn(offset, seen)
            seen.append(offset)
            if not data["slice"]["has_more"]:
                break
            offset = data["slice"]["next_offset"]
        else:
            self.fail("paging did not terminate")
        self.assertEqual(seen, list(range(0, 201, 20)))
        self.assertTrue(data["slice"]["capped"])

    def test_stream_path_window_covers_the_full_page_ceiling(self):
        store = FakeStore({"raw.stream": [{"i": i} for i in range(500)]})
        ok = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT",
             "path": "[249].i"},
            store=store))
        self.assertEqual(ok["status"], "ok")
        self.assertEqual(ok["data"]["payload"], 249)
        over = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT",
             "path": "[250].i"},
            store=store))
        self.assertEqual(over["status"], "error")
        self.assertIn("path index", over["reason"])

    def test_path_list_at_offset_ceiling_reports_capped(self):
        store = FakeStore({"raw.latest": {"items": list(range(300))}})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "path": "items", "offset": 200, "count": 20},
            store=store))
        data = envelope["data"]
        self.assertEqual(data["payload"], list(range(200, 220)))
        self.assertFalse(data["slice"]["has_more"])
        self.assertIsNone(data["slice"]["next_offset"])
        self.assertTrue(data["slice"]["capped"])
        self.assertEqual(data["slice"]["total"], 300)


class EnvelopeShapeTests(unittest.TestCase):
    """Probe-bounded deep reads must not be re-capped into marker dicts."""

    def test_path_list_count_above_ledger_cap_keeps_list_shape(self):
        store = FakeStore({"raw.latest": {
            "items": [{"i": i} for i in range(40)],
        }})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "path": "items", "count": 40},
            store=store))
        data = envelope["data"]
        self.assertIsInstance(data["payload"], list)
        self.assertEqual(len(data["payload"]), 40)
        self.assertEqual(data["slice"]["returned"], 40)
        self.assertFalse(envelope["budget_receipt"]["truncated"])
        self.assertNotIn("__envelope__", data["projection"]["omitted"])

    def test_manifest_children_above_ledger_cap_keep_list_shape(self):
        store = FakeStore({"raw.latest": {f"k{i}": i for i in range(40)}})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "manifest", "count": 40},
            store=store))
        children = envelope["data"]["manifest"]["children"]
        self.assertIsInstance(children, list)
        self.assertEqual(len(children), 40)
        self.assertFalse(envelope["budget_receipt"]["truncated"])

    def test_full_mode_keeps_raw_list_shape(self):
        store = FakeStore({"raw.latest": {
            "status": "ok", "items": list(range(40)),
        }})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "full"},
            store=store))
        self.assertEqual(envelope["data"]["payload"]["items"], list(range(40)))
        self.assertFalse(envelope["budget_receipt"]["truncated"])
        self.assertTrue(envelope["data"]["projection"]["complete"])


class CanonicalPathTests(unittest.TestCase):
    """Every omitted/withheld/truncated path must round-trip through path=."""

    def test_stream_view_paths_use_absolute_entry_indices(self):
        store = FakeStore({"raw.stream": [
            {"arr": [1, 2], **{f"k{j}": j for j in range(40)}}
            for _ in range(20)
        ]})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT",
             "offset": 5, "count": 2},
            store=store))
        projection = envelope["data"]["projection"]
        self.assertTrue(projection["omitted"])
        self.assertTrue(all(path.startswith(("[5].", "[6]."))
                            for path in projection["omitted"]))
        self.assertEqual(projection["withheld_arrays"],
                         ["[5].arr", "[6].arr"])

    def test_path_read_omissions_are_rooted_at_the_branch(self):
        payload = {"big": {f"field_{i:03d}": "x" * 200 for i in range(80)}}
        store = FakeStore({"raw.latest": payload})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "path": "big"},
            store=store))
        omitted = envelope["data"]["projection"]["omitted"]
        self.assertTrue(omitted)
        self.assertTrue(all(path.startswith("big.") for path in omitted))
        # The canonical path resolves back to the source value.
        token = probe._parse_path(omitted[0])
        self.assertNotIn(probe.PathError, [type(None)])
        self.assertEqual(probe._resolve_path(payload, token),
                         "x" * 200)

    def test_stream_path_omissions_are_rooted_at_the_entry(self):
        payload = {"big": {f"f{i}": "x" * 500 for i in range(80)}}
        store = FakeStore({"raw.stream": [payload]})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT",
             "path": "[0].big"},
            store=store))
        omitted = envelope["data"]["projection"]["omitted"]
        self.assertTrue(omitted)
        self.assertTrue(all(path.startswith("[0].big.") for path in omitted))

    def test_path_list_item_projection_paths_are_canonical(self):
        item = {"inner": {f"f{i}": "x" * 200 for i in range(80)}}
        store = FakeStore({"raw.latest": {"items": [item, item]}})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "path": "items", "count": 2},
            store=store))
        projection = envelope["data"]["projection"]
        self.assertTrue(projection["omitted"])
        self.assertTrue(all(path.startswith("items[0].inner.")
                            for path in projection["omitted"]))
        self.assertTrue(projection["truncated_values"])
        self.assertTrue(all(path.startswith("items[0].inner.")
                            for path in projection["truncated_values"]))

    def test_postgres_row_projection_paths_use_absolute_indices(self):
        row = {
            "id": 7, "payload": {f"k{i}": i for i in range(60)},
            "trigger": "t", "freshness": "f", "missing_inputs": [],
        }

        async def fake(_name, _symbol, **kwargs):
            return [row] if kwargs.get("offset") == 42 else []

        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "substrate", "symbol": "SOLUSDT",
             "substrate": "tape", "offset": 42, "count": 1},
            history_fetch=fake))
        self.assertEqual(envelope["status"], "ok")
        omitted = envelope["data"]["projection"]["omitted"]
        self.assertTrue(omitted)
        self.assertTrue(all(path.startswith("rows[42].")
                            for path in omitted))


class VenueAliasTests(unittest.TestCase):
    """One request must read one canonical venue across both stores."""

    def test_alias_resolves_before_the_data_filter(self):
        # scope.py freezes the vocabulary: perps is an accepted input alias
        # for futures. The probe resolves it BEFORE building Redis keys or a
        # Postgres filter, so a single request cannot read Redis under the
        # canonical venue while filtering the durable series under the alias.
        self.assertEqual(probe._venue("perps"), "futures")
        self.assertEqual(probe._venue("SPOT"), "spot")
        # Unknown tokens keep their legacy lowercase pass-through.
        self.assertEqual(probe._venue("fut"), "fut")

        captured: dict = {}

        async def fetch(_name, _symbol, **kwargs):
            captured["venue"] = kwargs.get("venue")
            return []

        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "evidence", "symbol": "SOLUSDT", "venue": "perps"},
            history_fetch=fetch))
        self.assertEqual(captured["venue"], "futures")
        self.assertEqual(envelope["data"]["venue"], "futures")


class PostgresOffsetTests(unittest.TestCase):
    """Offset, manifest and row-path addressing must agree past 50 rows."""

    def setUp(self):
        self.rows = [
            {"id": i, "payload": {"x": i}, "status": "ok"}
            for i in range(120)
        ]

    async def fetch(self, _name, _symbol, **kwargs):
        offset = kwargs.get("offset", 0)
        limit = kwargs.get("limit", 10)
        return self.rows[offset:offset + limit]

    async def count(self, _name, _symbol, **_kwargs):
        return len(self.rows)

    def dispatch(self, params, *, count_fn=True):
        kwargs = {"history_fetch": self.fetch}
        if count_fn:
            kwargs["history_count"] = self.count
        return run(probe.dispatch(
            "ns.read",
            {"namespace": "substrate", "substrate": "tape",
             "symbol": "SOLUSDT", **params},
            **kwargs))

    def test_manifest_uses_sql_offset_and_reports_true_total(self):
        envelope = self.dispatch(
            {"mode": "manifest", "offset": 60, "count": 5})
        data = envelope["data"]
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(
            [child["path"] for child in data["manifest"]["children"]],
            [f"rows[{i}]" for i in range(60, 65)])
        self.assertEqual(data["manifest"]["length"], 120)
        self.assertTrue(data["manifest"]["length_known"])
        self.assertEqual(data["slice"]["offset"], 60)
        self.assertEqual(data["slice"]["total"], 120)
        self.assertTrue(data["slice"]["has_more"])
        self.assertEqual(data["slice"]["next_offset"], 65)

    def test_manifest_without_count_marks_length_unknown(self):
        envelope = self.dispatch(
            {"mode": "manifest", "offset": 60, "count": 5},
            count_fn=False)
        manifest = envelope["data"]["manifest"]
        self.assertIsNone(manifest["length"])
        self.assertFalse(manifest["length_known"])
        self.assertIsNone(envelope["data"]["slice"]["total"])
        self.assertTrue(envelope["data"]["slice"]["has_more"])

    def test_path_can_read_rows_past_the_old_fifty_row_cap(self):
        envelope = self.dispatch(
            {"path": "rows[60].payload", "count": 5})
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["payload"], {"x": 60})

    def test_last_legal_page_paths_are_addressable(self):
        # offset=200 with count=50 is the widest legal page: the manifest may
        # advertise rows[200..249], and the drill-down must follow every path
        # the manifest emitted (same rule as stream entry paths).
        self.rows = [
            {"id": i, "payload": {"x": i}, "status": "ok"}
            for i in range(300)
        ]
        manifest = self.dispatch({"mode": "manifest", "offset": 200, "count": 50})
        children = manifest["data"]["manifest"]["children"]
        self.assertEqual(children[-1]["path"], "rows[249]")
        envelope = self.dispatch({"path": "rows[249].payload"})
        self.assertEqual(envelope["status"], "ok")
        self.assertEqual(envelope["data"]["payload"], {"x": 249})
        # One past the last addressable row is refused, not silently empty.
        over = self.dispatch({"path": "rows[250].payload"})
        self.assertEqual(over["status"], "error")
        self.assertIn("row index cap (249)", over["reason"])

    def test_path_rows_pages_at_sql_offset(self):
        envelope = self.dispatch(
            {"path": "rows", "offset": 60, "count": 5})
        data = envelope["data"]
        self.assertEqual([row["id"] for row in data["payload"]],
                         [60, 61, 62, 63, 64])
        self.assertEqual(data["path"], "rows")
        self.assertEqual(data["slice"]["offset"], 60)
        self.assertEqual(data["slice"]["total"], 120)

    def test_empty_postgres_paths_carry_a_projection(self):
        async def empty(*_a, **_k):
            return []

        for params in (
            {"path": "rows[0].payload"},
            {"mode": "manifest", "path": "rows[0]"},
        ):
            envelope = run(probe.dispatch(
                "ns.read",
                {"namespace": "substrate", "substrate": "tape",
                 "symbol": "SOLUSDT", **params},
                history_fetch=empty))
            self.assertEqual(envelope["status"], "empty")
            self.assertIn("projection", envelope["data"])
            self.assertTrue(envelope["data"]["projection"]["complete"])


class StreamLengthTests(unittest.TestCase):
    def test_manifest_reports_true_stream_length(self):
        store = FakeStore(
            {"micro.ofi": [{"i": i} for i in range(120)]},
            lengths={"micro.ofi": 120})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "micro.ofi", "symbol": "SOLUSDT",
             "mode": "manifest", "count": 5},
            store=store))
        data = envelope["data"]
        self.assertEqual(data["manifest"]["length"], 120)
        self.assertTrue(data["manifest"]["length_known"])
        self.assertEqual(data["slice"]["total"], 120)
        self.assertTrue(data["slice"]["has_more"])
        self.assertEqual(data["slice"]["next_offset"], 5)

    def test_view_slice_uses_true_stream_length(self):
        store = FakeStore(
            {"micro.ofi": [{"i": i} for i in range(120)]},
            lengths={"micro.ofi": 120})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "micro.ofi", "symbol": "SOLUSDT",
             "offset": 115, "count": 5},
            store=store))
        data = envelope["data"]
        self.assertEqual(data["slice"]["total"], 120)
        self.assertFalse(data["slice"]["has_more"])
        self.assertIsNone(data["slice"]["next_offset"])

    def test_store_without_length_metadata_reports_unknown(self):
        class NoLengthStore(FakeStore):
            read_stream_length = None

        store = NoLengthStore({"micro.ofi": [{"i": i} for i in range(5)]})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "micro.ofi", "symbol": "SOLUSDT",
             "mode": "manifest", "count": 5},
            store=store))
        manifest = envelope["data"]["manifest"]
        self.assertIsNone(manifest["length"])
        self.assertFalse(manifest["length_known"])


class FullPathPolicyTests(unittest.TestCase):
    def test_full_cannot_be_combined_with_path_on_redis(self):
        store = FakeStore({"raw.latest": {"big": {f"f{i}": i for i in range(20)}}})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "full", "path": "big"},
            store=store))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("namespace root", envelope["reason"])

    def test_full_cannot_be_combined_with_path_on_postgres(self):
        async def fake(*_a, **_k):
            return []

        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "substrate", "substrate": "tape",
             "symbol": "SOLUSDT", "mode": "full",
             "path": "rows[0].payload"},
            history_fetch=fake))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("namespace root", envelope["reason"])


class TruncatedValueTests(unittest.TestCase):
    def test_view_marks_leaf_truncation_incomplete(self):
        store = FakeStore({"raw.latest": {
            "long": "y" * 200, "ok": 1,
        }})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT"},
            store=store))
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertEqual(projection["truncated_values"], ["long"])
        self.assertEqual(projection["truncated_values_count"], 1)
        self.assertTrue(envelope["data"]["payload"]["long"].endswith("…"))

    def test_manifest_scalar_marks_value_truncated(self):
        store = FakeStore({"raw.latest": {"long": "y" * 200}})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "manifest", "count": 1},
            store=store))
        child = envelope["data"]["manifest"]["children"][0]
        self.assertTrue(child.get("value_truncated"))
        self.assertFalse(envelope["data"]["projection"]["complete"])
        self.assertIn("long",
                      envelope["data"]["projection"]["truncated_values"])

    def test_path_scalar_over_budget_marks_omitted_canonically(self):
        store = FakeStore({"raw.latest": {"blob": "y" * 7000}})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "path": "blob"},
            store=store))
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertEqual(projection["omitted"], ["blob"])


class DepthContractTests(unittest.TestCase):
    """Depth improvements: truthful manifests, selection, metadata and scope."""

    class CursorStore(FakeStore):
        async def read_stream_entries(
            self, namespace: str, *, ids: dict[str, Any], count: int | None = None,
            newest_first: bool = True, cursor: str | None = None,
        ) -> list[tuple[str, dict[str, Any]]]:
            self.calls.append((namespace, dict(ids), count, cursor))
            items = self.payloads[namespace]
            start = len(items) - 1 if cursor is None else int(cursor.split("-")[1]) - 1
            rows = [(f"id-{i}", items[i]) for i in range(start, -1, -1)]
            return rows[:count]

    def test_wide_manifest_keeps_children_and_reports_more(self):
        payload = {f"field_{i:03d}": "x" * 120 for i in range(50)}
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "manifest", "count": 50},
            store=FakeStore({"raw.latest": payload})))
        manifest = envelope["data"]["manifest"]
        self.assertGreater(len(manifest["children"]), 0)
        self.assertTrue(envelope["data"]["slice"]["has_more"])
        self.assertFalse(envelope["data"]["projection"]["complete"])

    def test_manifest_scalar_root_marks_value_truncated(self):
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "manifest", "path": "blob", "count": 1},
            store=FakeStore({"raw.latest": {"blob": "y" * 200}})))
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertIn("blob", projection["truncated_values"])

    def test_nested_list_item_projection_marks_complete_false(self):
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "path": "items", "count": 1},
            store=FakeStore({"raw.latest": {"items": [[1] * 10_000]}})))
        projection = envelope["data"]["projection"]
        self.assertFalse(projection["complete"])
        self.assertIn("items[0]", projection["withheld_arrays"])

    def test_dotted_top_level_keys_do_not_collide(self):
        view, omitted = probe.project({"a.b": 1, "a": {"b": 2}})
        self.assertEqual(view['["a.b"]'], 1)
        self.assertEqual(view["a.b"], 2)
        self.assertEqual(omitted, [])

    def test_age_recognizes_received_and_exchange_timestamps(self):
        old = 1_700_000_000_000
        for namespace, field in (
            ("micro.book", "received_ts_ms"),
            ("micro.book", "exchange_ts_ms"),
        ):
            envelope = run(probe.dispatch(
                "ns.read",
                {"namespace": namespace, "symbol": "SOLUSDT"},
                store=FakeStore({namespace: {field: old}})))
            self.assertIsNotNone(envelope["data"]["age_ms"], field)
            self.assertGreaterEqual(envelope["data"]["age_ms"], 0, field)

    def test_symbol_scoped_namespace_rejects_non_futures_venue(self):
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "substrate.tape", "symbol": "SOLUSDT",
             "venue": "spot"},
            store=FakeStore(PAYLOADS)))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("symbol-scoped", envelope["reason"])

    def test_fields_selects_exact_paths_in_one_read(self):
        payload = {
            "output": {"oi": {"decomposition": {"label": "LONGS CLOSING"}}},
            "weighted": 7,
            "unrelated": "ignored",
        }
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "fields": ["output.oi.decomposition", "weighted"]},
            store=FakeStore({"raw.latest": payload})))
        data = envelope["data"]
        self.assertEqual(data["payload"], {
            "output.oi.decomposition": {"label": "LONGS CLOSING"},
            "weighted": 7,
        })
        self.assertTrue(data["projection"]["complete"])
        self.assertEqual(data["namespace_info"]["id"], "raw.latest")

    def test_fields_miss_is_an_error_with_available_keys(self):
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "fields": ["missing.path"]},
            store=FakeStore({"raw.latest": {"present": 1}})))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("available:", envelope["reason"])

    def test_fields_rejected_for_stream_and_manifest(self):
        store = FakeStore({"raw.stream": [{"price": 1}]})
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT",
             "fields": ["price"]},
            store=store))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("latest document", envelope["reason"])
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "manifest", "fields": ["a"]},
            store=FakeStore({"raw.latest": {"a": 1}})))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("fields is only supported", envelope["reason"])

    def test_describe_mode_returns_static_metadata_without_a_store(self):
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "substrate.tape", "mode": "describe",
             "symbol": "SOLUSDT"}))
        self.assertEqual(envelope["status"], "ok")
        data = envelope["data"]
        self.assertEqual(data["namespace"], "substrate.tape")
        self.assertEqual(data["kind"], "latest")
        self.assertEqual(data["source"], "redis-live")
        self.assertTrue(data["meaning"])

    def test_full_preview_respects_the_inline_limit(self):
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "mode": "full"},
            store=FakeStore({"raw.latest": {"blob": "x" * 12_000}})))
        self.assertTrue(envelope["budget_receipt"]["truncated"])
        self.assertLessEqual(len(envelope["data"]["preview"]), 8_000)

    def test_cursor_pages_streams_without_shifting_offsets(self):
        store = self.CursorStore(
            {"raw.stream": [{"i": i} for i in range(10)]},
            lengths={"raw.stream": 10},
        )
        first = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT", "count": 2},
            store=store))
        self.assertEqual(first["data"]["payload"], [{"i": 9}, {"i": 8}])
        self.assertEqual(first["data"]["slice"]["next_cursor"], "id-8")
        second = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT", "count": 2,
             "cursor": first["data"]["slice"]["next_cursor"]},
            store=store))
        self.assertEqual(second["data"]["payload"], [{"i": 7}, {"i": 6}])
        self.assertEqual(second["data"]["slice"]["next_cursor"], "id-6")
        self.assertEqual(store.calls[-1][3], "id-8")

    def test_cursor_rejects_non_stream_and_path_combinations(self):
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.latest", "symbol": "SOLUSDT",
             "cursor": "id-1"},
            store=FakeStore({"raw.latest": {"a": 1}})))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("stream namespaces", envelope["reason"])
        envelope = run(probe.dispatch(
            "ns.read",
            {"namespace": "raw.stream", "symbol": "SOLUSDT",
             "path": "[0].i", "cursor": "id-1"},
            store=FakeStore({"raw.stream": [{"i": 1}]})))
        self.assertEqual(envelope["status"], "error")
        self.assertIn("path", envelope["reason"])


class HistoryCountValidationTests(unittest.TestCase):
    def test_count_validates_series_and_required_substrate(self):
        with self.assertRaises(ValueError):
            asyncio.run(history.count(
                "nope", "SOLUSDT", url="postgresql://x/y"))
        with self.assertRaises(ValueError):
            asyncio.run(history.count(
                "substrate", "SOLUSDT", url="postgresql://x/y"))
        with self.assertRaises(ValueError):
            asyncio.run(history.count(
                "evidence", "", url="postgresql://x/y"))


if __name__ == "__main__":
    unittest.main()
