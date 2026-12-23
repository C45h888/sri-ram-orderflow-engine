"""Read-surface declaration tests.

The declaration is the only thing standing between "the agent may read this"
and "the agent guesses at key names". These tests pin it to the store's own
``NAMESPACES`` table and to the tables the migrations leave behind.

Policy under test (v11): the model-facing tool is market.read (one required
namespace, view/manifest/full only); the runtime probe keeps its internal ns.read
reader; the old raw/tooling route is gone. The agent reads ALL market data and
evidence — raw evidence, the microstructure planes, and the durable series
substrate/evidence/tape. What stays closed is what is not market evidence or
belongs to the OOAgent: inference.* and canonical_output (including the
retired runs series), governance, telemetry, another agent's memory, poller
control, heartbeats.
"""

from __future__ import annotations

import json
import re
import unittest
from pathlib import Path

from market_service.runtime.redis_store import (
    ANALYSIS_NAMES,
    NAMESPACES,
    SUBSTRATE_NAMES,
)
from market_service.runtime import surface

_REPO = Path(__file__).resolve().parents[1]

_CREATE = re.compile(r"CREATE TABLE IF NOT EXISTS\s+([a-z_]+)")
_DROP = re.compile(r"DROP TABLE IF EXISTS\s+([a-z_]+)")
_EXPOSED = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _tables_after_migrations() -> set[str]:
    """Replay CREATE/DROP across the migration history (up-paths only)."""
    live: set[str] = set()
    sources = sorted((_REPO / "db" / "init").glob("*.sql"))
    sources += sorted((_REPO / "alembic" / "versions").glob("*.py"))
    for path in sources:
        text = path.read_text(encoding="utf-8", errors="ignore")
        if path.suffix == ".py":
            text = text.split("def downgrade", 1)[0]
        for name in _CREATE.findall(text):
            live.add(name)
        for name in _DROP.findall(text):
            live.discard(name)
    return live


class DeclarationShapeTests(unittest.TestCase):
    def test_nothing_is_unclassified(self):
        self.assertEqual(surface.validate(), [])

    def test_every_worker_projection_and_its_history_is_readable(self):
        readable = surface.readable_redis_ids()
        for name in SUBSTRATE_NAMES + ANALYSIS_NAMES:
            prefix = "substrate" if name in SUBSTRATE_NAMES else "analysis"
            self.assertIn(f"{prefix}.{name}", readable)
            self.assertIn(f"{prefix}.{name}.events", readable)

    def test_raw_evidence_is_readable(self):
        readable = surface.readable_redis_ids()
        for ns_id in ("raw.latest", "raw.stream", "micro.raw", "micro.book",
                      "micro.events", "derivatives.stream"):
            self.assertIn(ns_id, readable)

    def test_the_interpretation_is_closed(self):
        # Hermes interprets evidence itself; the OOAgent's conclusions (and
        # the FSM state embedded in them) are not its input.
        readable = surface.readable_redis_ids()
        self.assertNotIn("inference.latest", readable)
        self.assertNotIn("inference.stream", readable)

    def test_operational_planes_stay_closed(self):
        readable = surface.readable_redis_ids()
        for ns_id in ("governance.latest", "governance.stream",
                      "telemetry.events", "telemetry.latest",
                      "agent.artifacts", "poller.active", "poller.status",
                      "raw.dedupe"):
            self.assertNotIn(ns_id, readable)

    def test_heartbeats_stay_closed(self):
        readable = surface.readable_redis_ids()
        for name in SUBSTRATE_NAMES + ANALYSIS_NAMES:
            for prefix in ("substrate", "analysis"):
                self.assertNotIn(f"{prefix}.{name}.supervisor", readable)

    def test_every_closed_namespace_carries_a_reason(self):
        for item in surface.closed_redis_namespaces():
            self.assertTrue(item["reason"].strip(), item)
            self.assertNotEqual(item["reason"], "unclassified", item)

    def test_readable_and_closed_partition_the_store(self):
        readable = surface.readable_redis_ids()
        closed = {item["id"] for item in surface.closed_redis_namespaces()}
        self.assertEqual(readable | closed, set(NAMESPACES))
        self.assertFalse(readable & closed)

    def test_the_agent_sees_the_great_majority_of_the_store(self):
        readable = len(surface.readable_redis_ids())
        closed = len(surface.closed_redis_namespaces())
        self.assertGreater(readable, 40)
        # Every worker contributes a closed heartbeat marker, so the absolute
        # closed count grows with the plane. The guard is the ratio: the agent
        # must still see the majority of the store.
        self.assertGreater(readable, closed)


class RefusalTests(unittest.TestCase):
    def test_readable_namespace_resolves_to_its_spec(self):
        self.assertEqual(surface.require_readable("substrate.tape").id, "substrate.tape")
        self.assertEqual(surface.require_readable("micro.book").id, "micro.book")

    def test_governance_is_refused_with_the_reason(self):
        with self.assertRaises(surface.SurfaceRefusal) as ctx:
            surface.require_readable("governance.latest")
        self.assertIn("Governance", ctx.exception.reason)

    def test_unknown_namespace_is_refused(self):
        with self.assertRaises(surface.SurfaceRefusal) as ctx:
            surface.require_readable("market.wall_history")
        self.assertIn("no such namespace", ctx.exception.reason)


class PostgresClassificationTests(unittest.TestCase):
    def test_the_declared_tables_are_the_ones_the_migrations_leave(self):
        self.assertEqual(_tables_after_migrations(), set(surface.KNOWN_POSTGRES_TABLES))

    def test_dropped_tables_are_not_declared(self):
        for dead in ("market_run", "wall_snapshot", "keystone_history",
                     "inference_artifact", "signal_event", "market_snapshot"):
            self.assertNotIn(dead, surface.KNOWN_POSTGRES_TABLES)

    def test_all_declared_series_are_readable(self):
        self.assertEqual(
            [series for series, _, _ in surface.READABLE_POSTGRES],
            ["substrate", "evidence", "tape", "capture_segments",
             "capture_frames", "capture_transitions"],
        )
        for name in ("capture_segments", "capture_frames", "capture_transitions"):
            self.assertIn(name, surface.POSTGRES_SERIES)
            self.assertIn(name, surface.tool_schemas()[0]["parameters"]["properties"]["namespace"]["enum"])
        tape = dict((series, meaning) for series, _, meaning in surface.READABLE_POSTGRES)["tape"]
        self.assertIn("unproven", tape)

    def test_the_inference_ledger_is_closed(self):
        self.assertIn("canonical_output",
                      [table for table, _ in surface.CLOSED_POSTGRES])
        self.assertNotIn("runs", surface.POSTGRES_SERIES)
        self.assertEqual(
            surface.closed_series_reason("runs"),
            dict(surface.CLOSED_POSTGRES)["canonical_output"])
        self.assertEqual(
            surface.closed_series_reason("canonical_output"),
            dict(surface.CLOSED_POSTGRES)["canonical_output"])

    def test_every_closed_table_has_a_reason(self):
        for table, reason in surface.CLOSED_POSTGRES:
            self.assertTrue(reason.strip(), table)


class ToolContractTests(unittest.TestCase):
    def test_one_model_tool_named_market_read(self):
        tools = surface.tool_schemas()
        self.assertEqual([t["name"] for t in tools], ["market.read"])
        self.assertEqual(tools[0]["exposed"], "market_read")
        self.assertRegex(tools[0]["exposed"], _EXPOSED)

    def test_namespace_enum_is_the_whole_readable_surface(self):
        tool = surface.tool_schemas()[0]
        enum = set(tool["parameters"]["properties"]["namespace"]["enum"])
        expected = set(surface.readable_redis_ids()) | set(surface.POSTGRES_SERIES)
        self.assertEqual(expected, enum)
        self.assertNotIn("__surface__", enum)
        for closed in ("runs", "inference.latest", "inference.stream"):
            self.assertNotIn(closed, enum)

    def test_tool_description_covers_namespace_reads_not_removed_reports(self):
        description = surface.tool_schemas()[0]["description"]
        self.assertIn("namespace", description)
        self.assertIn("Pass `namespace`", description)
        self.assertNotIn("gold", description.lower())
        self.assertNotIn('mode="report"', description)
        self.assertNotIn("data.report", description)
        self.assertNotIn("runs", description)
        self.assertNotIn("__surface__", description)
        self.assertIn("data.projection", description)
        self.assertNotIn("code execution", description)
        self.assertNotIn("tooling helper", description)

    def test_schema_is_json_safe(self):
        json.dumps(surface.tool_schemas())

    def test_schema_declares_deep_read_parameters(self):
        tool = surface.tool_schemas()[0]
        props = tool["parameters"]["properties"]
        self.assertIn("path", props)
        self.assertIn("offset", props)
        self.assertIn("fields", props)
        self.assertEqual(props["mode"]["enum"],
                         ["view", "manifest", "full", "describe"])
        self.assertEqual(tool["parameters"]["required"], ["namespace"])
        self.assertIn("view (default)", props["mode"]["description"])
        self.assertIn("withheld_arrays", tool["description"])
        self.assertIn("truncated_values", tool["description"])
        self.assertIn("capped", tool["description"])
        self.assertIn("length_known", tool["description"])
        self.assertIn("manifest", tool["description"])
        self.assertIn("describe", tool["description"])
        self.assertIn("fields", tool["description"])


class PromptRenderingTests(unittest.TestCase):
    def test_prompt_names_both_sources(self):
        text = surface.prompt_section()
        self.assertIn("Redis live projections", text)
        self.assertIn("Postgres durable series", text)
        self.assertIn("substrate.tape", text)
        self.assertIn("raw.stream", text)
        self.assertNotIn("inference.latest", text)

    def test_prompt_marks_closed_families(self):
        text = surface.prompt_section()
        self.assertIn("CLOSED", text)
        self.assertIn("governance.*", text)
        self.assertNotIn("__surface__", text)

    def test_prompt_respects_the_char_cap(self):
        for cap in (600, 1200, 4000):
            self.assertLessEqual(len(surface.prompt_section(max_chars=cap)), cap)


class ManifestTests(unittest.TestCase):
    def test_surface_is_json_safe_and_sound(self):
        payload = surface.surface()
        self.assertEqual(payload["unclassified"], [])
        json.dumps(payload)

    def test_describe_reports_the_tool_name(self):
        described = surface.describe()
        self.assertEqual(described["tools"], ["market.read"])
        self.assertEqual(described["unclassified"], [])

    def test_surface_version_reflects_the_contract_revision(self):
        self.assertEqual(surface.SURFACE_VERSION, 12)
        self.assertEqual(surface.surface()["version"], 12)
        self.assertEqual(surface.describe()["version"], 12)


if __name__ == "__main__":
    unittest.main()


class AdvertisedToolTests(unittest.TestCase):
    """An advertised read tool must be a tool that exists (no phantoms)."""

    def test_read_surface_tools_are_the_declared_tools(self):
        from market_service.runtime import read_paths

        declared = {schema["name"] for schema in surface.tool_schemas()}
        self.assertEqual(set(read_paths.read_surface_tools()), declared)

    def test_every_advertised_name_is_not_a_phantom(self):
        from market_service.runtime import read_paths

        tools = read_paths.read_surface_tools()
        self.assertIn("market.read", tools)
        # Names that were advertised but implemented nowhere must never return.
        for phantom in (
            "market.derivatives",
            "market.keystone_history",
            "market.wall_history",
            "micro.capture_status",
            "micro.ofi_intervals",
            "substrate.read",
        ):
            self.assertNotIn(phantom, tools)

    def test_inventory_read_tools_are_derived_from_the_declaration(self):
        import asyncio

        from market_service.runtime import read_paths

        class _EmptyStore:
            venue = "futures"

            async def read(self, *args, **kwargs):
                return None

        inventory = asyncio.run(
            read_paths.read_surface_inventory(_EmptyStore(), "SOLUSDT"))
        declared = {schema["name"] for schema in surface.tool_schemas()}
        self.assertEqual(set(inventory["read_tools"]), declared)
