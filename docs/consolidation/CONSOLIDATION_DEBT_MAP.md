# Consolidation Debt Map — crypto-ai-anal

Status: historical audit output. Pass 1 execution is in
`PASS_1_EXECUTION.md`; remaining safe consolidation is recorded in
`PASS_2_EXECUTION.md`.
Companion data: `docs/consolidation/00_ground_truth_reachability.md` (static reachability + duplication measurements).
Method: AST import graph (379 `.py` files, relative imports + package `__init__` execution), difflib line-overlap,
symbol-level reference counts, registry/manifest enumeration, compose/script entrypoint extraction.
All claims carry `path:line` or a command-verifiable grep. Runtime-only questions are listed in §9.

---

## 1. Headline — the shape of the debt (read this first)

The premise "lots of dead code used only by its tests" is **mostly not true**; the real debt is a different shape
and it is larger in LOC than dead code:

| Vector | Volume | Confidence |
|---|---|---|
| **A. Duplicated live scaffolds** (2 containers, 2 runners, 2 tool modules, 2 FSMs, 23 cloned workers) | ~1.5k LOC collapsible | **High** (measured) |
| **B. Retired-generation shims still in the tree** (6 calculation compat seams + 1 pipeline shim + 1 horizon shim + 1 orphan) | 242 LOC + 10 test files | **High** |
| **C. Phantom / advertised-but-nonexistent tools** (`READ_SURFACE_TOOLS`: 6 of 9 names exist nowhere) | contract-level (worst kind of debt) | **High** |
| **D. Retired-system data types still defined** (`SpecialistReport`, `AnalystBriefing`, `GroupEnvelope`, `MarketRunEnvelope` refs) | ~300 LOC | **High** |
| **E. Hard-unreachable modules** | 18 files / **1,289 LOC** (1.9% of prod LOC) | **High** |
| **F. Symbol-level dead code** inside live modules | 8 symbols (~60 LOC); 2 test-only | **Medium-High** |
| **G. Test-only survivors** (prod code whose only real caller is a test) | ~670 LOC (`analysis/market.py`+`macro.py`+`cryptoquant.py`+`coingecko.py`) | **Medium** |

**Correction that changed the whole picture** (kept for honesty): a first-pass import analysis reported ~90 "dead"
modules (≈21k LOC). It was wrong — it mis-resolved relative imports (`from ..x import y`), which in this codebase
is the dominant import style. After fixing, **216 of 254 prod modules are import-reachable**. The debt is
*duplication of live code*, not mass dead code.

---

## 2. Vector A — duplicated live scaffolds (the biggest prize)

### A1. Two worker containers are near-clones
| pair | identical non-blank lines | of smaller |
|---|---|---|
| `substrate_worker/dain_container.py` ↔ `analysis_worker/analysis_container.py` | 141 | **57%** |
| `substrate_worker/runner.py` ↔ `analysis_worker/runner.py` | 94 | **68%** |
| `substrate_worker/tools.py` ↔ `analysis_worker/tools.py` | 17 (same API: `read_state`, `invoke_many`, `_project`, `_one`) | 18% |

Shared surface: `_dispatch_ticket`, `_governance`, `_health`, `_invoke`, `_settings`, `_status`, `_telemetry_status`,
`build_workers`, `run_forever`, `governance_from_env`, `_split_env`, `_symbols`, `main`.

**Action**: extract one `WorkerContainer` + `WorkerRunner` + `ToolProjection` base in a shared module
(`market_service/worker_plane/`), let both domains supply only `registry`, `plane_name`, `governance_fsm`.
**Expected**: −300 to −400 LOC, and the two planes stop drifting (they already have: `healthcheck.py` diverged, see A4).
**Risk**: medium (both containers are compose entrypoints; needs compose smoke).

### A2. Governance FSMs are copy-paste
`governance/analysis_fsm.py` ↔ `governance/calculation_fsm.py`: **26/60 identical non-blank lines (43%)**;
identical functions `_plane_rules`, `compute_concurrency`, `dispatch_group_rank`, `dispatch_intra_parallel`.
**Action**: one parameterised `PlaneFSM(plane_name, rules)`; two 3-line instantiations.
**Expected**: −50 LOC. **Risk**: low.

### A3. 23 workers share one 39% boilerplate skeleton
`substrate_worker/*_worker.py` (14) + `analysis_worker/*_worker.py` (9) = **3,894 non-blank lines**;
**1,523 lines (39%)** are byte-identical to the `ladders_worker.py` skeleton —
`compute`, `decide`, `probe`, `screen`, `_mid`, `_pairs`.
Pairwise symbol Jaccard 0.29–0.67 across every pair.
**Action**: move `probe/screen/_mid/_pairs/decide` up into `substrate_worker/core/base.py`
(which already exists at 1,015 LOC and already holds part of it — that is why the base is so large).
**Expected**: −1,000 LOC, plus every new worker becomes ~40 lines instead of ~200.
**Risk**: medium; must preserve each worker's `screen` differences. Start by extracting `_pairs`/`_mid` (pure helpers).

### A4. Healthchecks: three files, one job
| file | LOC | status |
|---|---|---|
| `substrate_worker/calc_healthcheck.py` | 29 | compose-invoked (`docker-compose.yml:264`) |
| `analysis_worker/healthcheck.py` | 34 | compose-invoked (`docker-compose.yml:313`) |
| `substrate_worker/healthcheck.py` | 85 | **not invoked anywhere** |

`analysis_worker/healthcheck.py` ↔ `substrate_worker/calc_healthcheck.py`: **21/29 identical (72%)**.
**Action**: one shared `worker_healthcheck(registry)` + two 1-line shims; delete the unused 85-line one.

### A5. Two persistence stores, one knowledge of keys
`runtime/redis_store.py` (1,305) and `runtime/postgres_store.py` (880) both own namespace/table vocabulary;
`runtime/surface.py` says it is *derived from* `redis_store.NAMESPACES` — good — but the Postgres side re-declares
its own series. Check before touching: the reader-role SQL (`db/reader_role.sql`) is a third declaration.

### A6. Microstructure fitting: checked, NOT duplicated
`fitting_route_a.py` (194), `fitting_route_b.py` (100), `fitting_route_c.py` (1,393), `fitting_composer.py` (631)
are all live (`microstructure/__init__.py:33-44` re-exports them; `discipline.py:13` uses route C;
`tools_legacy.py:136,162` call them). They are three *different* fits (price-impact / depth-scaling / OOS-verified),
not three copies. The duplication that exists is the **dispatcher** layer — see C5.

### A7. Telemetry hygiene exists three times
- `market_service/runtime/telemetry_hygiene.py` — 25 LOC, **unreachable shim** whose docstring says it exists
  "for discoverability".
- `docker-redis/telemetry_hygiene_local.py` — 168 LOC, the real one (invoked by `docker-redis/redis-entrypoint.sh:74`).
- `docs/TELEMETRY_HYGIENE_SPEC.md` — the contract.
**Action**: delete the shim (it imports nothing and is imported by nothing).

---

## 3. Vector B — retired-generation shims still carrying tests

Six modules exist **only** as re-export seams for the pre-`substrates/` calculation layout:

| shim | LOC | re-exports |
|---|---|---|
`calculations/flow.py` | 18 | `substrates/tape.py`
`calculations/orderbook.py` | 33 | `substrates/{anchors,density,ladders,migration}`
`calculations/technical.py` | 23 | `substrates/{technicals,large_print}`
`calculations/volume_profile.py` | 15 | `substrates/volume_profile`
`calculations/delta.py` | 19 | `substrates/delta`
`calculations/signals.py` | 12 | `substrates/signals`
`nooa_harness/pipeline.py` | 64 | `calculations/composition`
`runtime/horizon_spans.py` | 56 | retired horizon plane
`market_service/signals.py` | 2 | nothing (pure leftover)

Total 242 LOC. **Only tests import them** (import-graph verified). 10 test files reference them:
`test_calculations_m1.py`, `test_delta.py`, `test_keystone_history.py`, `test_legacy_signal_ports.py`,
`test_pipeline_formatting.py`, `test_signals.py`, `test_state_charter.py`, `test_wall_migration_extras.py`,
`test_wall_phase12.py`, `test_calculation_groups.py`.
`tests/test_substrate_graph.py:254-271` asserts *identity* between shim and substrate symbols (an explicit
compat-parity test — deleting a shim means deleting those assertions, not the substrate tests).

**Pass B action**: delete the 6 calculation shims + `signals.py` + `runtime/horizon_spans.py` + `pipeline.py`;
rewrite the 10 test files to import `calculations.substrates.*` / `calculations.composition` directly.
Expected net: −242 prod LOC, and the "old path still works" ambiguity disappears.
Risk: low (pure re-exports; the import-identity test proves equivalence).

---

## 4. Vector C — useless tools / phantom surfaces (highest severity, lowest effort)

### C1. `READ_SURFACE_TOOLS` advertises tools that do not exist
`market_service/runtime/read_paths.py:39` declares 9 agent-facing tool names. Verified against the whole repo
(`market_service/`, `hermes/`, `docker-compose.yml`) and against the probe's own `TOOL_NAMES = ("ns.read",)`
(`runtime/probe.py:45`) — **5 exist nowhere at all, 1 is stale, 3 are real**:

| name | implemented? |
|---|---|
`market.derivatives` | **no** — only `read_paths.py:40`
`market.keystone_history` | **no** — only `read_paths.py:42`
`micro.capture_status` | **no** — only `read_paths.py:45`
`micro.ofi_intervals` | **no** — only `read_paths.py:47`
`market.wall_history` | **no** — `surface.py:26` explicitly calls it *"the phantom `market.wall_history` tool"*
`substrate.read` | **stale** — exists as a name constant (`substrate_worker/tools.py:29 READ_TOOL`) and a CLI segment (`nooa_cli_ext.py:328`), but the agent tool was removed (`registry.py:44`) and it is not in the probe's `TOOL_NAMES` — an agent cannot call it
`market.read`, `micro.events`, `micro.evidence` | real

These strings are rendered into every empty-read response (`read_surface_inventory` → `read_tools`), so the
agent is told to call tools that cannot be called. This is the single cheapest, highest-value fix in the audit.
**Action**: derive the dict from `surface.tool_schemas()` (one source of truth, prevents the next drift) or prune
to the 3 real entries; add a test that every key resolves to a registered tool (the codebase already has the
pattern: `tests/test_probe_surface.py` guards namespace drift).

### C2. Probe surface is one tool; the CLI around it is dead
`runtime/probe.py:45` → `TOOL_NAMES = ("ns.read",)`. Everything else in the probe (1,616 LOC) is projection.
`commands/probe_cli.py` (98 LOC) and `commands/probe_schema.py` (67 LOC) are **unreachable**
(no compose command, no `[project.scripts]`, no shell script); only tests and docs reference them.
`probe_schema.py` is the *only* generator of `hermes/plugins/market/schemas.json` (`surface_version: 8`),
so it is a **manual build step, never automated** — drift risk, not dead code.
**Action**: either wire `probe_schema` into a compose/`scripts/` target (preferred) or fold it into the probe
`--schema` flag; delete `probe_cli.py` or move it to `scripts/`.

### C3. `nooa_cli_ext` has 33 commands, 2 with no doc/test reference
Full CLI tree enumerated: `store`, `poller`, `substrate`, `memory`, `microstructure`, `inference`, `target`
groups. Two commands are referenced nowhere (docs, scripts, tests): `scope` and the `microstructure` group entry.
Also `market.cli` duplicates surfaces that also exist as probe routes (`substrate.read` exists as both a CLI
command and a tool name).
**Action**: confirm usage from the operator, then drop `scope` / fold `microstructure` into `substrate`.

### C5. One advertised tool can never succeed (duplication already produced a defect)
`nooa_harness/inference/tooling/tools_legacy.py:145-165` — `dispatch_calc_fit_depth_scaling` (the
`calc.fit.depth_scaling` tool) computes `fm.fit_price_impact(...)` at line 159 and then feeds `[fit]` (a single
block) into `fm.fit_depth_scaling(...)`. `fit_depth_scaling` requires ≥3 blocks, so the tool returns
`status="insufficient"` every time — a copy-paste clone of the sibling `dispatch_calc_fit_price_impact`
(lines 115-143). This is the clearest proof that the duplication is not cosmetic: it is already shipping broken
behaviour behind a plausible-looking tool name.
**Action**: rewrite the dispatcher to read replay events into ≥3 blocks (or delete the tool from `TOOL_NAMES`,
`TOOL_PHASE`, `CAPABILITIES` and the KB prompt that advertises it).

### C6. Two independent HTTP clients inside Hermes (resolved — pruned 2026-12-18)
`hermes/tooling/probe_client.py` and the duplicate `urllib` client were removed together
with the raw probe route and `execute_code`. `hermes/plugins/market/__init__.py` now owns
the only Hermes HTTP client, targeting `/tool/ns.read`.

### C7. Doc/code drift: ARCHITECTURE.md body cites deleted code (scope-F; parent re-verified)
`ARCHITECTURE.md:3-9` carries a HISTORICAL banner, but the body (~lines 133-200) still reads present-tense
"is/reads/runs" about code that **does not exist**: `market_service/commands/harness.py`, `nooa_harness.suite`,
`AnalystBriefing.from_controller_text`, `pipeline.run_cycle`, `pipeline.run_group_cycle`, `build_group_envelopes`
(all absent by grep). `docs/RUNTIME_CONFORMITY.md` §4 already lists this as a pending "full rewrite next pass".
**Action**: do that rewrite. Risk low, doc-only.

### C4. Three read surfaces for one dataset
1. `hermes/plugins/market/__init__.py` (model-facing `market.read`; `hermes/tooling/` is retired)
2. `market_service/runtime/read_paths.py` + `probe.py` + `surface.py` (probe reads)
3. `market_service/interaction_plane/reads.py` (CLI segment reads, "moved verbatim out of harness.py")
and a fourth lens: `substrate_worker/tools.py` / `analysis_worker/tools.py` `read_state`.
Each has its own age/serialisation logic. `runtime/read_paths.py` docstring openly says its predecessors were
retired for serving "frozen-or-absent data" — so this seam has already bitten once.

**Correction (scope-F, parent-confirmed)**: Hermes is **not** a server-side duplicate of `read_paths` — it is a
thin HTTP client to the probe, and `probe.py` + `surface.py` is the sole canonical implementation since `a8e96ad`.
The Hermes duplication is *within* Hermes (C6). The genuine remaining overlap is item 3 plus the `read_state`
lenses, which should call `runtime/read_paths.py`.

---

## 5. Vector D — retired-system types still defined

`docs/RUNTIME_CONFORMITY.md` §"Deferred C" names what is **explicitly NOT active**:
`CodeActStrategy`, controller+specialists suite, `MarketRunEnvelope`, `SpecialistReport`/`AnalystBriefing`,
`GROUP_MAP`/`GroupEnvelope`, autonomous wake plane. Present in the tree today:

| symbol | where | LOC | constructed anywhere? |
|---|---|---|---|
`SpecialistReport` | `runtime/contracts.py:565-672` | 108 | **no** (0 call sites) |
`AnalystBriefing` | referenced in `runtime/contracts.py:360,453,684,818` (docstrings + siblings) | ~100 | **no** |
`GroupEnvelope` | `nooa_harness/contracts.py:143-237` | 95 | tests only (`test_substrate_graph.py`) |
`MarketRunEnvelope` | `runtime/read_paths.py` docstring (declared retired), `nooa_harness/contracts.py` | — | — |
`GROUP_MAP` | `calculations/composition.py` (live, used by `governance/manifest.py:112`), `nooa_harness/contracts.py` | — | live — **keep** |
`CodeActStrategy` | **gone** | — | — |

**Action**: delete `SpecialistReport`/`AnalystBriefing` (0 call sites, 0 constructs) and the `MarketRunEnvelope`
comments; keep `GROUP_MAP` (genuinely live) — the trap here is that a name from the retired list is still load-bearing.
**Good news**: `bedrock.py`, `agents.py`, `suite.py`, `memory_skill.py`, `engine/membrane.py`, `engine/core/fire.py`,
`pipeline_inference.py` — all named as retired in docs — are **actually gone**. The retirement discipline mostly held.

---

## 6. Vector E — hard-unreachable modules (the honest dead set)

18 files, **1,289 LOC** (1.9% of prod). Import-unreachable *and* not an entrypoint:

| LOC | file | note |
|---|---|---|
| 315 | `.monitor/orderflow_monitor.py` | outside the package; no references anywhere |
| 250 | `docker-redis/redis_prune_local.py` | **not** dead — invoked by `docker-redis/redis-entrypoint.sh:79` via `python3 /usr/local/bin/...`; counted here only because it is out-of-tree |
| 168 | `docker-redis/telemetry_hygiene_local.py` | same as above (`redis-entrypoint.sh:74`) |
| 98 | `commands/probe_cli.py` | see C2 |
| 67 | `commands/probe_schema.py` | see C2 (manual schema generator) |
| 64 | `nooa_harness/pipeline.py` | re-export shim of `calculations.composition` |
| 56 | `runtime/horizon_spans.py` | retired horizon plane, tests only |
| 45 | `snapshot.py` + 45 `commands/snapshot.py` | **duplicated pair** — `snapshot.py:18` and `commands/snapshot.py:18` are the same `analyze()` wrapper; only `README.md` invokes them |
| 32 | `commands/health.py` | README only |
| 26 | `runtime/telemetry_hygiene.py` | see A6 |
| 33+23+19+19+15+12+2 | calculation shims + `signals.py` | see §3 |

**Truly deletable after removing the two out-of-tree redis scripts (418 LOC, live via the redis entrypoint) from the count: 871 LOC.**

`scripts/capture_bookticker.py`, `scripts/deploy-vps.sh`, `scripts/hermes_shell_check.sh` are referenced by
nothing (no compose/Makefile/CI) but each carries its own usage docstring and is manual-ops by design — treat as
"documented manual tools", **not** dead (scope-F F-11). Optionally cross-link them from a `scripts/README.md` so the
next audit doesn't re-flag them.
**Also note the duplicate pair `snapshot.py` / `commands/snapshot.py`** — two files, same 45 lines.

---

## 7. Vector F/G — symbol-level dead code and test-only survivors

Symbol scan over the 216 live modules (n = 1,355 top-level symbols):

| bucket | count |
|---|---|
`LIVE_EXTERNAL` (referenced by another live module) | 796 (58.7%) |
`SELF_ONLY` (used only inside its own module — fine, just private) | 405 (29.9%) |
`SELF+TESTS` (own module + tests) | 117 (8.6%) |
`TEST_ONLY` | **2** — `runtime/contracts.py::normalize_adjudication`, `substrate_worker/tools.py::invoke_tool_names` |
`NOWHERE` (referenced nowhere at all) | 35 → **8 real** (27 are `nooa_cli_ext` click commands registered by decorator, i.e. live via CLI string) |

The 8 truly-unreferenced symbols:
`calculations/composition.py::{_taker_buy_share,_oi_pct_change,_net_buy_share}`,
`runtime/surface.py::_is_unclassified`, `commands/telemetry.py::read_main`,
`nooa_harness/contracts.py::require_key`, `inference/tooling/tools_forward.py::_fit_for_horizon`,
`engine/core/context.py::recover_tool_failure`.

**Test-only survivors (masked by eager `__init__` re-export):**
`market_service/analysis/__init__.py:3` does `from .market import analyze, render`. That single eager import
drags in `analysis/market.py` (399) → `analysis/macro.py` (93) → `clients/cryptoquant.py` (151) and
`clients/coingecko.py` (29). Verified path (BFS): `analysis_container → analysis_worker/auction_worker →
analysis/__init__ → analysis/market.py`. Call analysis shows `analyze()` has **one** live caller:
`tests/test_contract.py:55` (plus the dead `snapshot.py`). Total **672 LOC reachable-by-import, dead-by-call**.
(`analysis/liquidations.py` and `analysis/oi.py` are NOT in this set — their workers import them directly;
`clients/websocket.py` is live via `ingest → microstructure/capture → clients`.)
**Action**: make `analysis/__init__.py` lazy (PEP 562 `__getattr__`) or delete the standalone analyzer path;
confirm with the operator whether the Phase-1 `snapshot` CLI is still wanted.

**Placeholder flagging works**: the codebase's reachability inflation is a *general* hazard — any module imported by a
package `__init__` looks live. Treat import-reachability as an **upper bound** in future audits.

---

## 8. Recommended consolidation passes (sequenced, lowest risk first)

| # | Pass | Files touched | Est. LOC out | Risk | Gate |
|---|---|---|---|---|---|
| 1 | Delete phantom tool names from `READ_SURFACE_TOOLS`; add a test asserting every advertised tool resolves | `runtime/read_paths.py` + 1 test | 6 contract lines | **very low** | `pytest tests/test_probe_surface.py tests/test_market_plugin.py` |
| 2 | Delete 0-callsite retired types (`SpecialistReport`, `AnalystBriefing`, `MarketRunEnvelope` refs) | `runtime/contracts.py`, `nooa_harness/contracts.py` | ~210 | low | `pytest tests/test_nooa_contracts.py tests/test_runtime_contracts.py` |
| 3 | Delete dead modules: `.monitor/orderflow_monitor.py`, `runtime/telemetry_hygiene.py`, `snapshot.py` **or** `commands/snapshot.py`, `commands/health.py`, `commands/probe_cli.py` | 5–6 files | ~450 | low | import smoke + `pytest -q` |
| 4 | Delete the 6 calculation compat shims + `pipeline.py` + `runtime/horizon_spans.py`; repoint the 10 tests to `substrates.*`/`composition` | 8 files + 10 tests | ~240 | low-med | `pytest tests/test_substrate_graph.py tests/test_signal* tests/test_calculations_m1.py` |
| 5 | Make `analysis/__init__.py` lazy; decide the standalone analyzer's fate (`+ analysis/market.py, macro.py, clients/cryptoquant.py, clients/coingecko.py`) | 5 files | ~670 | med | `pytest tests/test_contract.py tests/test_analysis_*` |
| 6 | Unify the two governance FSMs into one parameterised `PlaneFSM` | 3 files | ~50 | low | governance tests |
| 7 | Unify healthchecks (`worker_healthcheck` + 2 shims); drop the unused 85-line one | 3 files | ~110 | low | compose healthcheck smoke |
| 8 | Extract `WorkerContainer`/`WorkerRunner`/`ToolProjection` base for the two containers | 6+ files | ~350 | med-high | both compose services boot + `/health` |
| 9 | Lift `probe/screen/_mid/_pairs/decide` into `substrate_worker/core/base.py` across 23 workers | 24 files | ~1,000 | med-high | `pytest tests/test_worker_conformance.py tests/test_wave*_workers.py` |
| 10 | Collapse the three read surfaces onto `runtime/read_paths.py` | 4+ files | ~200 | med | probe + hermes integration |

Total across the 10 passes: **≈3.1k LOC (~4.7% of the 65.7k prod LOC)**. Passes 1–5 are mechanical and cover
~1.6k LOC plus one live contract bug (phantom tools) and one shipped-broken tool (C5). Passes 8–10 are where the
structural win is (~1.5k LOC) but they need runtime verification because they change compose entrypoints.

---

## 9. Looks dead but is NOT (do not delete)

| thing | why it looks dead | proof it is alive |
|---|---|---|
`nooa_harness/engine/{gates,kb,controller,fsm,loop_states,llm,schemas,config}.py` | only imported from `engine/__init__.py` and `core/*` | `core/{gather,runner,reasoning,driver,wake,output,validation}.py` import `gates` etc. — genuinely live |
`nooa_harness/inference/tooling/registry.py` `TOOL_NAMES` (30+ `calc.*`/`memory.*`) | looks like an unused registry | Runtime A (OO Agent) surface per `docs/RUNTIME_CONFORMITY.md` §"Runtime A" |
`engine/fsm.py` vs `engine/loop_states.py` | looks like two state machines | `fsm.py:73-77,214,230,501,595` derives from `loop_states`; layering is real (L1 workflow / L2 legality) |
`calculations/composition.py` `GROUP_MAP`, `SUBSTRATE_GRAPH` | name appears in the retired-systems list | `governance/manifest.py:112` and `substrate_worker` read it |
`substrate_worker/*_worker.py` | "imported only by `__init__`" | they are **registry-driven**: `WORKER_REGISTRY` (`substrate_worker/__init__.py:41`) + `ANALYSIS_WORKER_REGISTRY` (`analysis_worker/__init__.py:36`) instantiate by name |
`commands/nooa_cli_ext.py` 27 "NOWHERE" symbols | no Python identifier references | click commands registered by decorator (`@store_group.command("namespaces")` etc.), invoked from the CLI string |
`docker-redis/*.py` | import-unreachable | invoked by `docker-redis/redis-entrypoint.sh:74,79` inside the redis container |
`hermes/tooling/*` | removed | retired with the raw route and code-execution helper; not part of the runtime |
`alembic/versions/*.py` (25 files) | import-unreachable | alembic discovers by file scan — these are live migrations |
`engine/__init__.py` `_extract_json_object` etc. compat shims | look like leftovers | kept deliberately for test-pinned import paths; deleting them breaks `tests/test_engine.py` only — a judgement call, not free debt |

---

## 10. Open questions that need a runtime check (not decidable statically)

1. ~~Is the **hermes `market.read` report parity** still transitional?~~ Resolved: the report/raw path and
   `execute_code` helper are removed; `market.read` is the only model data path.
2. Which `substrate.*` namespaces actually carry data at runtime? `read_surface_inventory` enumerates
   `WORKER_REGISTRY` and reports `present: false` for anything never written — worth one `compose up` + probe call
   to confirm the 14 substrate workers are all producing.
3. Is the Postgres `substrate/evidence/tape` series set still the one `surface.py` declares, or has a migration
   (`0019_drop_dead_planes`, `0020_drop_dead_chains`) removed one? Check against a live schema.
4. `analysis_worker/stage_worker.py`, `demand_worker.py`, `path_absorption_worker.py`, `floor_ledger_worker.py`,
   `regime_worker.py`, `auction_worker.py` — registered but not obviously dispatched in the compose default run;
   needs one runtime cycle to see which fire.
5. `governance/ledger.py` — is the ledger actually written on the live path (it is imported), and is anything
   *reading* it for enforcement, or is it observation-only?

---

## 10b. Claims checked and REFUTED (do not re-derive)

| claim (scope-F scout) | verdict | proof the parent ran |
|---|---|---|
"`hermes/plugins/market/schemas.json` is stale, fails `probe_schema --check` (v8 vs v9, `mode=report`)" | **refuted** | `.venv/bin/python -m market_service.commands.probe_schema --check` → `schemas: hermes/plugins/market/schemas.json is current (1 tools)`, exit 0. File: `surface_version: 9`, tool `market.read`; `surface.py:38` `SURFACE_VERSION = 9`; `_MODES = ("view","manifest","full")` at `hermes/plugins/market/__init__.py:27` matches `surface.py`. No drift. |
"`docs/nooa-kb` (360K) is baked into 4 images for a retired generation; `engine/config.py` has no live importers" | **refuted** | live chain: `commands/nooa_cli.py:37` → `nooa_cli_ext` → `inference_runner.py:30` `from market_service.nooa_harness.engine import InferenceEngine` → `engine/core/driver.py:124` `from ..config import (...)` and `driver.py:186` `SystemPromptCache(...)` → `engine/kb.py:38-39` imports `_TOOL_MANIFEST` / `_MEMORY_PROTOCOL`, resolved at `engine/config.py:212` to `docs/nooa-kb/behavior/*.md`. The KB is read on the live OOAgent cycle — **keep the Dockerfile COPY**. |

## 11. What the audit could not settle (rate-limited subagents)

Seven scoped subagents were dispatched (engine core, inference/tools, workers, calculations, runtime surfaces,
hermes/deploy, test-only sweep). minimax returned a hard quota 429 for every lane; the OpenRouter fallback enforces
a ~3-request in-flight budget and killed most lanes mid-run. **Lane F (hermes/deploy/docs) completed** — its
verified findings are folded in above as C6, C7 and §10b, and its two headline corrections were themselves checked
and refuted. Everything else is the parent's own measurement.

Where a second pair of eyes would still add value: per-symbol call graphs inside `engine/core/*` (8 files, 1.2k LOC),
and a true call-graph reachability pass — this audit used symbol-reference counts, which cannot see through dynamic
dispatch (`WORKER_REGISTRY`, click decorators) or shell invocation (`docker-redis/*`, a blind spot the F lane
correctly identified).

---

## 12. Lane reports landed (scope B + scope C) — headline deltas

Two of the seven scout lanes completed and their full reports now live beside this file; their findings are **not**
re-merged into the sections above (they are large and self-contained), so read them as the detailed annexes:

- `docs/consolidation/B_nooa_inference.md` — NOOA inference plane, tool registry, failure substrate (47 findings B-01…B-47, full 26-tool table, failure-path liveness map).
- `docs/consolidation/C_workers.md` — substrate/analysis workers + analysis layer (28 findings W-01…W-28, worker inventory for 14+9 workers, 4 correctness risks R-1…R-4).
- Lane E (runtime surfaces) **timed out** at 1800s — the runtime/commands/governance/clients material in §4 above is the parent's own and stands alone.

### B — what changes the picture
- **`TOOL_NAMES` is NOT phantom-heavy** (parallel to §4 C1, different table): 26 registry keys = 26 executor branches = 26 `TOOL_OUTPUT_SCHEMAS`. The phantoms are in `interaction_plane/segments.py:31,37,43` — `micro.status/events/ofi/evidence` are *namespaces* advertised as tools, `inference.trigger` has no implementation, `poller-symbols/poller-status` were pruned — and they are printed into every `--json` CLI header (`prompts.py:62` → `nooa_cli_ext.py:326`).
- **8 of 26 tools have no arg contract** (`TOOL_ARG_CONTRACTS` has 18 rows): `micro.replay, micro.fit_beta, calc.observation.build, calc.fit.price_impact, calc.fit.depth_scaling, calc.scenario.evaluate, calc.feature.build, calc.derived_diagnostic`. And `TOOL_OUTPUT_SCHEMAS` + `tool_schema_block()` have **zero prod callers** (`kb.py:43` imports it and never calls it) — the model is never shown output schemas.
- **`calc.feature.build` is advertised-only** — no chain, no planner, not in any `TASK_CHAINS`.
- **The whole tool-mirror repair branch is unreachable**: `ToolMirrorWorker` + `recover_tool_failure` (0 callers) + `signal_and_route_failure` + `signal_failure`/`mediate`/`invoke`/`MAX_RETRIES` are test-only; `tool_intent` is read but never assigned.
- **Failure governance is narrower than the docs**: `FAILURE_FSM.classify` + `FailureSubstrate.dispatch` run only for narration-class failures (`context.py:683-718`); every other kind goes `run_runtime_failure` and bypasses the classification/policy tables.
- **Generation conflict (decision-gated, not deletion):** Route A/B legacy tools (`calc.ofi.intervals`, `calc.depth.average`, `calc.observation.build`, `calc.fit.*`, `calc.scenario.evaluate`) coexist with Track-D forward tools (`calc.forward.*`), both live in `chain.py`, `driver.py`, `task_directive.py`, `gates.py`.

### C — what changes the picture
- **One clone, not 40 dead modules**: 12 substrate workers carry a **1,261-LOC copy** of `SubstrateBase.decide` (`core/base.py:324-461`); pairwise similarity 0.85 over 66 pairs; `anchors`/`ladders`/`tiers` `decide()` are byte-identical. Deleting the overrides + adding a `screen` hook ≈ **−1,150 LOC**.
- **Highest-risk coupling (W-10):** `substrate_worker/tools.py:66-70` and `analysis_worker/tools.py:66` construct a **second, un-governed worker instance** in the live process on the same consumer group + supervisor key; it skips the governor, ignores cooldown env, and `_tick` SETEX-overwrites the live key. Fix by reusing `CalcHttpApp.workers` / `AnalysisHttpApp.workers` — but only after R-1.
- **Correctness risks found while auditing (static, verify at runtime):** **R-1** heartbeat and dedupe share one Redis key and `_tick` overwrites it every cycle, so the dedupe Lua cannot suppress repeats in the live loop (HIGH); **R-2** `runner.py:213` discards one XREADGROUP batch with `noack=True` (permanent loss); **R-3** invoke resets live observability (`fired`, `last_error`); **R-4** analysis control plane binds `0.0.0.0` on the compose default network.
- **Additional dead/unwired surfaces**: `analysis_worker/runner.py` `run_forever`+`main` (not in compose), `governance/__init__.py:93` `governor_for_plane` (0 callers), `governance/analysis_fsm.py:37` `ANALYSIS_HEAVY` (never read; names no real worker), `substrate_worker/healthcheck.py:74-99` `run_check/main` (compose uses `calc_healthcheck`), `governance/*_fsm.py` `dispatch_intra_parallel()` (test-only), `analysis/wall_migration.py:61` `fuel_ratio` (test-only).
- **Independent confirmation of §7 G**: `analysis/__init__.py:3` eager import verified by import probe (`sys.modules` after importing one analysis worker contains `analysis.market`, `analysis.macro`, `clients.binance`); removal ≈ **680 LOC** pending a product/doc decision (README documents the CLI).
- **`substrate_worker/runner.run_once` is NOT dead** (used by `dain_container --once`) — it carries the R-2 bug; replace, don't delete silently.
