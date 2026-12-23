"""External read surface — what the interpretation agent may read, and why.

One declaration, three consumers:

* the probe's tool schema (``tool_schemas``),
* the prompt section the model reads (``prompt_section``),
* the operator surface (``surface``).

Policy (2026-12-15, revised): the agent gets **all of the market data and
evidence** — every substrate and analysis projection, the raw evidence behind
them, the microstructure planes, and the durable Postgres series
``substrate``/``evidence``/``tape``. What stays closed is what is not market
evidence or belongs to the OOAgent: the inference cycle (``inference.*`` and
the ``canonical_output`` ledger, including the retired ``runs`` series),
governance projections, operational telemetry, another agent's memory,
poller control, and the worker heartbeat markers.

The reasoning: an interpreter that must guess at half the evidence will
confabulate the other half. The boundary that matters is not "which numbers
may it see" but "may it write or trigger anything" — and it may not.

Derived from :data:`market_service.runtime.redis_store.NAMESPACES`, so the
readable set cannot drift from the store's own declaration. A namespace that
matches no rule is *unclassified*: :func:`validate` reports it and
``tests/test_probe_surface.py`` fails. That is the guard against the drift
that produced the phantom ``market.wall_history`` tool.

Write-side: nothing in this module reads or writes a store. It is a table.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from market_service.runtime.redis_store import NAMESPACES, Namespace

SURFACE_VERSION = 12

#: Not market data — the operational/foreign planes. Everything else in
#: ``NAMESPACES`` is readable.
CLOSED_PREFIXES: tuple[str, ...] = (
    "governance.",   # plane-legality audit
    "telemetry.",    # operational telemetry
    "agent.",        # another agent's memory
    "poller.",       # control-plane state
    # The inference cycle is the OOAgent's product, not market data. Hermes
    # interprets the evidence itself; serving the engine's conclusions (and
    # the FSM state embedded in them) would couple the two planes.
    "inference.",
)

#: Key-keeping internals that look like data and are not.
CLOSED_EXACT: dict[str, str] = {
    "raw.dedupe": "Idempotency guard for the poller's write path — housekeeping, not evidence.",
}

#: Postgres series this runtime exposes. ``(series, table, meaning)``.
READABLE_POSTGRES: tuple[tuple[str, str, str], ...] = (
    (
        "substrate", "substrate_calculation",
        "Durable per-substrate calculation rows with their payloads, newest "
        "first. The only place a projection's history can be compared across "
        "cycles. Requires the `substrate` argument.",
    ),
    (
        "evidence", "microstructure_evidence",
        "Durable fit-evidence windows: price-impact and depth-scaling "
        "measurements with the window they were measured over.",
    ),
    (
        "tape", "microstructure_event_tape",
        "Durable raw microstructure event tape. Unnormalised, and the ground "
        "truth behind the microstructure projections. New rows may carry "
        "segment_id/frame_seq/quote_seq/source_quality provenance; legacy "
        "NULL-provenance rows are unproven and never exact continuity evidence.",
    ),
    (
        "capture_segments", "microstructure_capture_segment",
        "Durable capture segments/epochs and their committed coverage "
        "watermark: open/close reasons, boundary clocks, raw/quote sequence "
        "watermarks and policy config.",
    ),
    (
        "capture_frames", "microstructure_capture_frame",
        "Durable raw depth-frame chain metadata: frame sequence, Binance "
        "update-id ranges and futures pu linkage, timestamps, payload digest "
        "and produced quote-sequence link.",
    ),
    (
        "capture_transitions", "microstructure_capture_transition",
        "Durable capture quality/liveness state transitions with observer and "
        "commit clocks, segment link and sanitized error code.",
    ),
)

#: Postgres tables that exist and are deliberately unreadable.
CLOSED_POSTGRES: tuple[tuple[str, str], ...] = (
    ("canonical_output", "The inference cycle's ledger — the OOAgent's product, not market evidence."),
    ("agent_memory", "Another agent's memory. It is not evidence about the market."),
    ("governance_ledger", "Governance projections — the audit of plane legality, not market evidence."),
    ("runtime_telemetry_event", "Operational telemetry, not market evidence."),
    ("analyst_briefing", "Legacy table with no live writer; anything there is stale."),
)

#: Every Postgres table the migrations leave behind. Pinned by a test that
#: parses the alembic history, so a new table fails the suite until it is
#: classified here.
KNOWN_POSTGRES_TABLES: frozenset[str] = frozenset(
    {table for _, table, _ in READABLE_POSTGRES}
    | {table for table, _ in CLOSED_POSTGRES}
)

POSTGRES_SERIES: frozenset[str] = frozenset(s for s, _, _ in READABLE_POSTGRES)

#: Retired series names that must still refuse with the closed table's reason
#: rather than "no such namespace". ``runs`` was the old name for the
#: ``canonical_output`` ledger.
CLOSED_POSTGRES_SERIES: dict[str, str] = {
    "runs": "The inference cycle's ledger — the OOAgent's product, not market evidence.",
    "canonical_output": "The inference cycle's ledger — the OOAgent's product, not market evidence.",
}


class SurfaceRefusal(Exception):
    """A read that the declaration refuses, with the reason to report."""

    def __init__(self, namespace: str, reason: str) -> None:
        super().__init__(f"{namespace}: {reason}")
        self.namespace = namespace
        self.reason = reason

    def to_dict(self) -> dict[str, str]:
        return {"namespace": self.namespace, "reason": self.reason}


@dataclass(frozen=True)
class ReadableNamespace:
    """One readable Redis namespace, in the shape the tools and prompt need."""

    id: str
    kind: str
    writer: str
    meaning: str
    age_field: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "kind": self.kind,
            "writer": self.writer,
            "meaning": self.meaning,
            "age_field": self.age_field,
        }


# ---------------------------------------------------------------------------
# Redis classification
# ---------------------------------------------------------------------------

def _closure_rule(ns: Namespace) -> tuple[bool, str]:
    """Classify one namespace. Returns ``(readable, reason_or_empty)``."""
    if ns.id in CLOSED_EXACT:
        return False, CLOSED_EXACT[ns.id]
    if ns.id.endswith(".supervisor"):
        return False, "Worker heartbeat marker — liveness, not evidence."
    if ns.id.startswith(CLOSED_PREFIXES):
        if ns.id.startswith("governance."):
            return False, "Governance projections — plane-legality audit, not market evidence."
        if ns.id.startswith("telemetry."):
            return False, "Operational telemetry, not market evidence."
        if ns.id.startswith("agent."):
            return False, "Another agent's memory. It is not evidence about the market."
        if ns.id.startswith("poller."):
            return False, "Control-plane state, not evidence."
        if ns.id.startswith("inference."):
            return False, (
                "The OOAgent's own conclusions and FSM state. Hermes "
                "interprets the evidence itself; this is not its input."
            )
    return True, ""

def readable_redis_namespaces() -> list[ReadableNamespace]:
    """Every readable Redis namespace, in id order."""
    out: list[ReadableNamespace] = []
    for ns_id in sorted(NAMESPACES):
        spec = NAMESPACES[ns_id]
        readable, _ = _closure_rule(spec)
        if not readable:
            continue
        out.append(ReadableNamespace(
            id=spec.id,
            kind=spec.kind,
            writer=spec.writer,
            meaning=spec.description or f"{spec.id} projection.",
            age_field="computed_at_ms" if spec.kind == "latest" else None,
        ))
    return out


def closed_redis_namespaces() -> list[dict[str, str]]:
    """Every closed Redis namespace with the reason to report."""
    out: list[dict[str, str]] = []
    for ns_id in sorted(NAMESPACES):
        readable, reason = _closure_rule(NAMESPACES[ns_id])
        if not readable:
            out.append({"id": ns_id, "reason": reason or "unclassified"})
    return out


def readable_redis_ids() -> frozenset[str]:
    return frozenset(ns.id for ns in readable_redis_namespaces())


def describe_namespace(namespace: str) -> dict[str, Any] | None:
    """Static declaration metadata for one readable Redis or Postgres target."""
    if namespace in POSTGRES_SERIES:
        for series, table, meaning in READABLE_POSTGRES:
            if series == namespace:
                return {
                    "namespace": series,
                    "id": series,
                    "kind": "series",
                    "source": "postgres-durable",
                    "table": table,
                    "meaning": meaning,
                    "writer": "durable worker history",
                    "age_field": None,
                }
        return None
    for ns in readable_redis_namespaces():
        if ns.id == namespace:
            return {
                "namespace": ns.id,
                "id": ns.id,
                "kind": ns.kind,
                "source": "redis-live",
                "writer": ns.writer,
                "meaning": ns.meaning,
                "age_field": ns.age_field,
            }
    return None


def require_readable(namespace: str) -> Namespace:
    """Return the namespace spec, or refuse with the declared reason."""
    spec = NAMESPACES.get(namespace)
    if spec is None:
        raise SurfaceRefusal(namespace, "no such namespace in the store's declaration")
    readable, reason = _closure_rule(spec)
    if not readable:
        raise SurfaceRefusal(
            namespace,
            reason or "unclassified — it must be declared readable or closed in surface.py",
        )
    return spec


def closed_series_reason(namespace: str) -> str | None:
    """Declared refusal reason for a retired/closed Postgres series name."""
    return CLOSED_POSTGRES_SERIES.get(namespace)


def validate() -> list[str]:
    """Unclassified Redis namespaces and Postgres tables. Empty means sound."""
    problems: list[str] = []
    for table in sorted(KNOWN_POSTGRES_TABLES):
        if table not in {t for _, t, _ in READABLE_POSTGRES} and table not in {t for t, _ in CLOSED_POSTGRES}:
            problems.append(f"postgres:{table}")
    return problems


# ---------------------------------------------------------------------------
# The declaration itself
# ---------------------------------------------------------------------------

def redis_surface() -> dict[str, Any]:
    readable = readable_redis_namespaces()
    closed = closed_redis_namespaces()
    return {
        "readable": [ns.to_dict() for ns in readable],
        "closed": closed,
        "counts": {"readable": len(readable), "closed": len(closed)},
    }


def postgres_surface() -> dict[str, Any]:
    return {
        "readable": [
            {"series": series, "table": table, "meaning": meaning}
            for series, table, meaning in READABLE_POSTGRES
        ],
        "closed": [{"table": table, "reason": reason} for table, reason in CLOSED_POSTGRES],
        "counts": {
            "readable": len(READABLE_POSTGRES),
            "closed": len(CLOSED_POSTGRES),
        },
    }


def surface() -> dict[str, Any]:
    """The declaration as the model receives it, JSON-safe."""
    return {
        "version": SURFACE_VERSION,
        "sources": {
            "redis": redis_surface(),
            "postgres": postgres_surface(),
        },
        "unclassified": validate(),
    }


# ---------------------------------------------------------------------------
# Tool contract — the Hermes market read surface
# ---------------------------------------------------------------------------

def _exposed(name: str) -> str:
    """Provider-safe function name (OpenAI-compatible names allow no dots)."""
    return name.replace(".", "_")


def tool_schemas() -> list[dict[str, Any]]:
    """The single model-facing read tool the Hermes plugin registers.

    ``view``/``manifest``/``full`` expose one isolated namespace through the
    runtime's deepened namespace reader. The probe's internal
    ``/tool/ns.read`` endpoint is not exposed to the model directly.
    """
    namespaces = sorted(readable_redis_ids() | POSTGRES_SERIES)
    return [
        {
            "name": "market.read",
            "exposed": _exposed("market.read"),
            "description": (
                "Pass `namespace` to read one SOLUSDT runtime namespace "
                "through `market.read`. "
                "Use `mode=\"view\"` (default; bounded citable scalar view; "
                "add `fields` to select canonical paths in one call), "
                "`mode=\"manifest\"` (immediate child paths and kinds; "
                "`length_known` is false when a paged total is unknown), "
                "`mode=\"full\"` (namespace root, still bounded), or "
                "`mode=\"describe\"` (static namespace metadata). Use `path` "
                "with `offset`/`count` to read a branch or page lists, "
                "streams and durable series. Every successful response carries "
                "`namespace_info`; data reads also carry `data.projection`; "
                "`complete` is false "
                "when fields were omitted, arrays withheld, or strings "
                "truncated (`omitted`, `withheld_arrays`, `truncated_values`). "
                "`data.slice` carries `total`, `returned`, `has_more`, "
                "`next_offset`, `capped`. `null` means not provided — never "
                "zero. Closed namespaces are refused with the reason — report "
                "the refusal, do not retry."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mode": {
                        "type": "string",
                        "enum": ["view", "manifest", "full", "describe"],
                        "description": (
                            "view (default): bounded scalar view of one "
                            "namespace. manifest: canonical child paths. "
                            "full: namespace root, still bounded. describe: "
                            "static namespace metadata and source. `namespace` "
                            "is required in every mode."
                        ),
                    },
                    "namespace": {
                        "type": "string",
                        "enum": namespaces,
                        "description": (
                            "Read target: a readable Redis namespace id or a "
                            "Postgres series. Required."
                        ),
                    },
                    "symbol": {
                        "type": "string",
                        "description": "Instrument, e.g. SOLUSDT (default).",
                    },
                    "venue": {
                        "type": "string",
                        "enum": ["futures", "spot"],
                        "description": "Default futures; the runtime captures futures.",
                    },
                    "count": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 50,
                    "description": (
                        "Page size: entries for a stream, rows for a "
                        "series, items in a list at `path`, or manifest "
                        "children (default 5; 20 for path/manifest). Stream "
                        "views are additionally capped at 30 entries per "
                        "page; extra indices are named in projection.omitted "
                        "and remain addressable by path within the readable "
                        "window."
                    ),
                    },
                    "offset": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 200,
                        "description": (
                            "Skip this many entries/rows/children/items. "
                            "Applies to streams/series/manifest when path is "
                            "omitted, or to a list addressed by path; "
                            "data.slice carries has_more/next_offset/capped. "
                            "Pages stop at the offset ceiling (200)."
                        ),
                    },
                    "path": {
                        "type": "string",
                        "description": (
                            "Canonical path into the payload (copy paths from "
                            "mode=manifest), e.g. output.large_prints, "
                            "futures.order_book.bids, or rows[0].payload. "
                            "Keys with dots use bracket form [\"53.9\"]."
                        ),
                    },
                    "fields": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 20,
                        "description": (
                            "For mode=view on a latest document namespace, "
                            "select up to 20 canonical paths in one call. "
                            "Each path must exist; missing paths return an "
                            "error rather than a partial map."
                        ),
                    },
                    "cursor": {
                        "type": "string",
                        "description": (
                            "Opaque stream-entry cursor from a previous "
                            "mode=view response (`data.slice.next_cursor`). "
                            "Continues a newest-first stream page without "
                            "relying on a shifting offset; stream namespaces "
                            "only."
                        ),
                    },
                    "substrate": {
                        "type": "string",
                        "description": "Worker name, required when namespace=substrate.",
                    },
                },
                "required": ["namespace"],
            },
        }
    ]


# ---------------------------------------------------------------------------
# Prompt rendering — the same declaration, as text the model can read
# ---------------------------------------------------------------------------

_CLOSED_FAMILIES: tuple[tuple[str, str], ...] = (
    ("*.supervisor", "Worker heartbeats — liveness, not evidence."),
    ("raw.dedupe", "Poller write-path housekeeping."),
    ("inference.*, runs/canonical_output", "The OOAgent's conclusions and FSM state — not market evidence, and never this agent's input."),
    ("governance.*, telemetry.*, agent.artifacts, poller.*", "Not market evidence."),
)


def prompt_section(max_chars: int = 4000) -> str:
    """Compact text form: readable ids, then the closed families."""
    lines: list[str] = [
        "MARKET READ SURFACE (read-only; market.read is the model door)",
        "",
        "Redis live projections (age_ms on every read):",
    ]
    lines.extend(f"  {ns_id}" for ns_id in sorted(readable_redis_ids()))
    lines.append("")
    lines.append("Postgres durable series (newest first, bounded):")
    lines.extend(f"  {series}" for series, _, _ in READABLE_POSTGRES)
    lines.append(
        "  Continuity meaning: capture_segments are epochs/watermarks, "
        "capture_transitions are quality states, capture_frames are the raw "
        "sequence/update-id chain; tape rows without segment provenance are "
        "unproven. See market-doctrine before claiming continuity."
    )
    lines.append("")
    lines.append(
        "DEEP READS: mode=\"manifest\" lists paths; path=\"...\" reads one "
        "branch; offset/count page lists, streams and rows; data.slice.has_more "
        "tells you to continue; mode=\"full\" is namespace-root raw only; "
        "mode=\"describe\" gives static metadata; fields=[...] selects paths "
        "in one view read.")
    lines.append("")
    lines.append("CLOSED — a refusal is a finding; do not retry:")
    lines.extend(f"  {family}: {reason}" for family, reason in _CLOSED_FAMILIES)

    text = "\n".join(lines)
    if len(text) <= max_chars:
        return text
    marker = "\n  … surface truncated; the full declaration is available to the operator"
    return text[: max(0, max_chars - len(marker))].rstrip() + marker


def describe() -> dict[str, Any]:
    """Manifest for the operator CLI and the tests."""
    return {
        "version": SURFACE_VERSION,
        "redis_readable": sorted(readable_redis_ids()),
        "redis_closed": [item["id"] for item in closed_redis_namespaces()],
        "postgres_readable": [series for series, _, _ in READABLE_POSTGRES],
        "postgres_closed": [table for table, _ in CLOSED_POSTGRES],
        "unclassified": validate(),
        "tools": [tool["name"] for tool in tool_schemas()],
    }


__all__ = [
    "CLOSED_EXACT",
    "CLOSED_POSTGRES",
    "CLOSED_POSTGRES_SERIES",
    "CLOSED_PREFIXES",
    "KNOWN_POSTGRES_TABLES",
    "POSTGRES_SERIES",
    "READABLE_POSTGRES",
    "SURFACE_VERSION",
    "ReadableNamespace",
    "SurfaceRefusal",
    "closed_redis_namespaces",
    "closed_series_reason",
    "describe_namespace",
    "describe",
    "postgres_surface",
    "prompt_section",
    "readable_redis_ids",
    "readable_redis_namespaces",
    "redis_surface",
    "require_readable",
    "surface",
    "tool_schemas",
    "validate",
]
