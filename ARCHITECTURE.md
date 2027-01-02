# Market Flow — Phase 1 Architecture

Status: CONFORMITY SPLIT — see `docs/RUNTIME_CONFORMITY.md` (CURRENT).
Governing: `docs/CANONICAL_RUNTIME_DOCTRINE.md` (CURRENT).
**Stage 5 (2027-01-02):** the OO/NOOA runtime is RETIRED — `nooa_harness/`,
the `ooagent` service, the `./nooa` CLI mount and the `nooa` SDK are
deleted. Every passage below that presents `pipeline.run_cycle`, `suite`,
`inference_runner`, the Invocation plane, `GROUP_MAP` / `GroupEnvelope`, or
the four-specialists+controller suite as live is HISTORICAL; the surviving
runtime is the ingest / calculation / analysis / governance workers plus the
Hermes shell described in `docs/RUNTIME_CONFORMITY.md`.
`docs/NOOA_RUNTIME_AUDIT.md` and `docs/NOOA_HARNESS_ARCHITECTURE.md` are
historical records.

## Goal

Build a trustworthy, inspectable market-data system for a human trader. It collects and explains conditions; it does not place, size, or manage orders.

## Target flow

```text
Binance spot + USD-M futures
            |
            v
  collector (30-second snapshots)
            |
            +--> deterministic signal rules --> signal_event
            |
            v
        PostgreSQL
            |
            v
Nous/Hermes analyst chat --> evidence-backed market assessment --> human decides
```

## What gets stored

- `market_snapshot`: normalized price, depth imbalance, timed spot/futures CVD, funding, mark/index, OI, and measurement coverage.
- `signal_event`: only meaningful, deterministic state changes with their input evidence. Persistent conditions remain visible in snapshots but do not spam identical events every polling interval.

Raw every-trade storage is intentionally deferred. It is expensive, retention-heavy, and is not needed to preserve the current discretionary workflow. Add it later only for replay/backtesting or forensic tape work.

## Operating rules

1. Deterministic calculations produce facts and signals first.
2. Nous/Hermes may interpret database-backed evidence, but never invent missing evidence.
3. A human explicitly approves every trade; there is no exchange private key or execution service in this stack.
4. Each signal records the values that caused it, so chat conclusions can be audited.
5. The collector records actual trade-window coverage. A fixed number of trades must never silently be labeled a five- or fifteen-minute window.

## Migration path

1. Start the collector and compare its snapshots against the current scripts during live sessions.
2. ✅ DONE — reusable calculations extracted from the legacy scripts into tested canonical modules; legacy scripts migrated and deleted (provenance: `market_service/manifest.MIGRATIONS`).
3. Add a read-only `market briefing` query for Nous/Hermes over the collated
   Redis/PostgreSQL run envelope, `latest_market_state`, and recent
   `signal_event` rows.
4. Add dashboards, replay/backtests, and optional LLM summarization only after data quality is proven.

## Run

```bash
cp .env.example .env
# Set a strong POSTGRES_PASSWORD and keep .env private.
docker compose up --build
```

The database is bound only to `127.0.0.1:5433`. To inspect recent evidence:

```bash
docker compose exec postgres psql -U marketflow -d marketflow -c 'SELECT symbol, observed_at, price, spot_buy_share, futures_buy_share FROM latest_market_state;'
```

## Known Phase 1 limits

- One venue: Binance is useful but not the whole market.
- L2 depth is a point-in-time snapshot and can be cancelled; it is evidence, not proof of support or resistance.
- Signals are alerts for human review, not trading recommendations.

## Target architecture (the shape we're building toward)

Shared domains each get their own container, so the runtime is broken along
data-point boundaries, not as one giant app:

```text
                 ┌─────────────────────────────────────────────┐
   Binance REST  │  clients/ data-access container            │  pulls raw
   CoinGecko     │  (market_service.clients + data pullers)   │  evidence
   CryptoQuant   └──────────────────┬──────────────────────────┘
                 ┌──────────────────┴──────────────────────────┐
                 │  calculations container                     │  pure math:
                 │  (flow, orderbook, volume, technical)       │  no I/O
                 └──────────────────┬──────────────────────────┘
                 ┌──────────────────┴──────────────────────────┐
                 │  analysis container                         │  regime/OI/
                 │  (market, oi, liq, macro, auction, demand,  │  walls/stage
                 │   regime, wall_migration, path_absorption)  │
                 └──────────────────┬──────────────────────────┘
                                    ▼
                 aggregated in  Redis  (live/collated)  +  Postgres  (durable)
```

Each container = one shared domain, run together, all feeding the same
aggregation layer. Clean separation of concerns — a calc change doesn't touch
the data path.

## Migration status (completed)

All legacy exploratory scripts have been fully migrated into `market_service`
(provenance in `market_service/manifest.MIGRATIONS`) and deleted. There is no
`legacy/` tree, and nothing inside `market_service` imports from it.

| Domain | Modules |
|---|---|
| data-access | `market_service.clients.*` |
| calculation | `calculations.flow`, `orderbook`, `volume_profile`, `technical`, `signals` |
| analysis | `analysis.market`, `oi`, `liquidations`, `macro`, `auction`, `demand`, `regime`, `wall_migration`, `path_absorption`, `stage` |

## Current implementation status

"All scripts run and give clean market data to the Hermes harness." Verified:
every canonical module imports, the `run_all` gate is green, and the canonical
test suite is green. The live collation seam is also operational: a SOLUSDT
`MarketRunEnvelope` can be persisted to PostgreSQL and published to Redis with
the same `run_id`.

## Runtime topology (current reality)

The four-node pipeline (data-access → calculations → analysis → collator
sequenced by a timer orchestrator over `stream:commands`) has been **replaced
by a harness-owned pipeline**:

* `market_service.poller` — 5-second firehose; the ONLY process that touches
  the live Binance API for core data. Normalizes trades at the client
  boundary and atomically appends raw evidence to the Redis stream
  (`SET latest` + `XADD` in one Lua script, deduped on `observed_at_ms`).
* `market_service.nooa_harness.pipeline.run_cycle` — the canonical
  collation seam. Reads the raw window from Redis (deduping trades by
  aggregate id), merges on-demand derivative evidence (cache-first, 5-min
  TTL), runs the deterministic calculations and analysis sections, and
  collates one immutable `MarketRunEnvelope` (Postgres first, then Redis).
  One Redis connection + one Postgres connection per cycle, shared by every
  persistence seam.
* `market_service.nooa_harness.suite` — the interpretation plane. Four
  specialists + one controller read a bounded LLM projection of the
  envelope; raw model text crosses back into typed state only via
  `SpecialistReport.from_llm_text` / `AnalystBriefing.from_controller_text`.
* `market_service.microstructure.capture` — isolated WebSocket depth-delta
  capture (spot), feeding its own ledger namespace; never touches the
  poller path. Also appends ONE status-transition entry to
  ``marketflow:stream:microstructure:status:{venue}:{SYMBOL}`` ONLY on
  state change (running -> gap -> reconnecting -> ...), the event-driven
  companion to its latest-key status payload.
* `market_service.nooa_harness.inference_runner` — the ONLY invocation seam
  (interaction plane). ``run_inference_once(force/task/envelope)`` runs ONE
  task-directed cycle: the CLI ``--force`` trigger synthesizes a manual
  ``WakeEnvelope`` via ``engine.acquire_manual_wake`` (or the caller injects
  one directly), the ``--task`` hypothesis steers narration and persists on
  ``deterministic_state.task``. No worker, no loop, no trigger matrix — the
  autonomous wake plane was removed and the CLI surfaces are the only trigger.

### Invocation plane (CLI trigger -> engine cycle)

The inference engine runs ONE task-directed cycle per CLI invocation — never
autonomously. ``engine.acquire_manual_wake`` is the only envelope factory
(CLI ``--force`` trigger); the in-memory envelope plus the ``--task``
hypothesis go straight to ``engine.run_cycle``. Engine-side ``run_cycle``
keeps the identical discipline: gather (capabilities) -> hard
gate (NULL interpretation on insufficient, zero tokens) -> narrate (staged
P1→P6 tool rounds) -> Postgres-first persist -> memory proposals (LLM proposes,
engine disposes).

### Calculation-model groups (Pass 3 pivot)

`nooa_harness.pipeline.GROUP_MAP` is the single source of truth for the
segregated command surface (`--wall` / `--flow` / `--structure` /
`--positioning` in `commands/harness.py`). Each group runs only the
calculation/analysis sections it needs:

| Group | Calculations | Analysis |
|---|---|---|
| `wall` | orderbook | wall_migration, path_absorption, oi |
| `flow` | flow, bucketed_cvd, correlation, technical | demand, auction, delta |
| `structure` | volume_profile, technical | regime, stage |
| `positioning` | — | oi |

Section dependencies resolve automatically (`turnover`/`signals` → `flow`;
`correlation` shares `bucketed_cvd` with the bucketed section; `regime` →
`flow`; `wall_migration` → `orderbook`). The monolithic run-cycle
(`--analyze`) stays the canonical persisted-envelope path.

### Specialized group envelopes — the interpretation read plane

The canonical `MarketRunEnvelope` is the **persisted audit record**; what
analysts READ are specialized `GroupEnvelope` contracts
(`nooa_harness/contracts.py`, schema_version=1):

* `pipeline.run_group_cycle` reads raw evidence **directly from the Redis
  store** (no monolithic envelope, no persistence), runs only the requested
  group's sections, and emits one typed `GroupEnvelope` per group with its
  own `run_id`.
* `pipeline.build_group_envelopes` deterministically projects a persisted
  canonical envelope into the four group envelopes, preserving its
  `run_id` so every specialist claim stays audit-linked to one run.
* `pipeline.build_controller_view` gives the controller a compact
  cross-group block (bounded headlines per group) instead of the
  monolithic envelope.
* `SPECIALIST_GROUP_KINDS` assigns each NOOA specialist its group:
  delta_orderflow→flow, macro→structure, open_interest→positioning,
  liquidations→wall.

Every group envelope carries `evidence_headlines` (compact snake_case
scalars: price, funding, OI) and arrays bounded at emission (128-item cap
with explicit `__truncated__` markers). Group envelopes fit the LLM context
**by construction** — the monolithic envelope's `bounded_envelope_view`
collapse path (realistic envelopes degraded to identity-only views) no
longer participates in the read path.

### Time & coverage semantics

- `evidence.observed_at` is the source snapshot time, not the harness read
  time.
- `coverage.evidence` (per envelope) records MEASURED window coverage:
  actual trade span, dedupe effectiveness, snapshot count, and stream
  staleness — never just the requested window.
- `derivatives_meta` records the 5-minute bar period and per-series bar
  counts so derivative series horizons (N × 5 min) are explicit regardless
  of the requested 15m/1h/4h window.

## Governed telemetry kernel

The runtime mirror lives in `market_service/telemetry_kernel/` and records what
an owning FSM has ALREADY decided. It is an observation surface, never a
control bus:

```text
owning component produces typed state intent
  -> existing domain FSM / governance boundary adjudicates it
  -> kernel receives the adjudication receipt
  -> idempotent PostgreSQL ledger (runtime_telemetry_event)
  -> bounded Redis streams + latest projections
  -> read-only operational/trace views
```

Boundaries that hold by construction:

- **The FSM decides.** Telemetry records adjudicated state and cannot mutate
  canonical state, advance the agentic board, or resolve/override cadence.
- **Pure state only.** State facts, verdict references, provenance, and bounded
  diagnostic codes. No raw evidence, prompts, model prose, or credentials —
  `contracts._validate_state` refuses them at admission.
- **Declared provenance.** `contracts._EVENT_OWNERS` is the owner-to-event
  admission matrix (poller, capture, the 12 calculation workers, the 6 analysis
  workers, cycle_controller). Undeclared owners and cross-plane emissions are
  refused.
- **Isolated storage.** Redis keys live under `marketflow:telemetry:*`
  (`events:` / `latest:` / `health:` / `cursor:`); the durable ledger is the
  separate `runtime_telemetry_event` table. Nothing writes
  `marketflow:latest:substrate:*`, `analysis:*`, `governance:*`,
  `market_run`, or `inference_artifact`.
- **Failure is surfaced, never fatal.** A sink failure is retried, counted, and
  written to `telemetry:health:<owner>`; it never reverses a transition the
  owning FSM already returned as governed.
- **Deterministic replay.** `event_id` is a hash of owner + subject +
  sequence + time + state, so retries collapse to one row. Projections are
  pure reducers over ordered events and rebuild from PostgreSQL.

Operator reads use `docker compose exec -T calculation python -m
market_service.commands.operator_inspect telemetry status` or `telemetry read
--plane <plane> --owner <owner> --subject-id <id>`. Projection rebuild remains
separate explicit legacy maintenance, not a read flag on this path. See the
[operator runbook](docs/HERMES_MIGRATION_STAGE2.md). The agent plane gets no
arbitrary telemetry access.

## Deferred (next phases)

- Add Redis node instance/session keyspaces for future model reads.
- Deterministic-logic layer over Redis; Postgres as durable ledger.
