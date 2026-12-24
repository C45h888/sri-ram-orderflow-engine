# Consolidation Pass 2 — execution log

Scope: complete the remaining safe, behaviour-preserving consolidation items
from `CONSOLIDATION_DEBT_MAP.md` — governance dispatch duplication, worker
healthcheck duplication, the two worker-plane scaffolds, shared order-book
helpers and shared read projections — plus the remaining dead-module decision.
No Hermes package, migration boundary, wire contract, worker compute math, or
Phase 3.4 work beyond 34-0/34-1 is part of this pass.

Verification: `python -m pytest -q` (Python 3.12 container) →
**2207 passed, 3 skipped, 345 subtests passed**. Baseline before edits was the
same (2207 passed, 3 skipped, 345 subtests).

A regression file for the shared scaffold,
`tests/test_worker_plane_consolidation.py`, was added after the pass and
passes 4/4 tests. A later full-suite run observed 2 unrelated failures in
`tests/test_hermes_scenario.py::ScenarioSchemaTests` and
`tests/test_stage3_live_scenario.py::LiveAttestationTests` caused by
concurrent uncommitted edits outside this pass in
`market_service/market_calculation/{hermes_schema,operation,registry,live_tools}.py`,
`market_service/runtime/scenario_inputs.py` and
`market_service/commands/scenario_server.py`; none of those files are part of
this pass.

---

## 1. Governance FSM dispatch/concurrency (Debt Map A2 / pass 6)

- `market_service/governance/fsm.py`: `PlaneGovernanceFSM` now owns the
  generic `dispatch_group_rank`, `dispatch_intra_parallel` and
  `compute_concurrency` methods driven by declared plane tables
  (`DISPATCH_LIGHT`, `DISPATCH_HEAVY`, `DISPATCH_DEFAULT_RANK`,
  `DISPATCH_INTRA_PARALLEL`, `COMPUTE_CONCURRENCY`).
- `calculation_fsm.py` and `analysis_fsm.py` now carry only their plane
  tables, rules and aliases for old constant names. The duplicate dispatch
  methods are gone; calculation keeps unknown-rank 2, analysis keeps 1.

## 2. Healthchecks (Debt Map A4 / pass 7)

- New `market_service/worker_plane/healthcheck.py` owns supervisor-key
  liveness (`check_workers`), starvation diagnostics (`check_starvation`) and
  the shared container CLI (`run_container_healthcheck`).
- `substrate_worker/healthcheck.py` is now a compatibility facade;
  `substrate_worker/calc_healthcheck.py` and
  `analysis_worker/healthcheck.py` are thin wrappers. Compose module names
  and exit semantics are unchanged.

## 3. Shared worker-plane scaffold (Debt Map A1 / pass 8)

New package `market_service/worker_plane/`:

- `container.py` — `WorkerHttpApp` owns the common `/governance`, `/health`,
  `/status`, `/telemetry` and `/dispatch-ticket` handlers, telemetry shape
  and dispatch-ticket validation. `CalcHttpApp` / `AnalysisHttpApp` remain
  the entry classes and keep their plane-specific `/invoke` and status
  projection behaviour.
- `runner.py` — shared env parsing, symbol resolution, Redis/PG handles,
  governor construction, provenance logging, worker gather/stop and PG close.
  Both `runner.py` modules keep their public entry points and env names.
- `tools.py` — shared projection (`project_entry`) and named/snapshot read
  route (`read_projected_state`). Both worker `tools.read_state` functions
  keep their existing output keys and full-mode behaviour.
- `books.py` — shared `pairs()` and `mid()` helpers for the 9 workers that
  duplicated them. Worker-local `_pairs` / `_mid` names remain where tests or
  calling code used them; only the implementations are shared.

No response shapes, Redis keys, worker groups, governance decisions or
compose commands changed. Correctness findings R-1…R-5 from
`C_workers.md` are deliberately not fixed here; they are behaviour changes,
not consolidation.

## 4. Remaining dead-module decision (Debt Map A7 / pass 3 leftovers)

- Deleted `market_service/runtime/telemetry_hygiene.py` (discoverability-only
  shim; the real cleaner is `docker-redis/telemetry_hygiene_local.py`).
  Updated `docs/TELEMETRY_HYGIENE_SPEC.md` and the generated source list.
- Retained, because they are live documented/tested operator surfaces, not
  dead code: `commands/probe_cli.py` (Stage 2/3 operator runbooks),
  `commands/probe_schema.py` (`test_market_plugin` drift guard and documented
  schema emitter), `commands/health.py` (README operator check), and
  `.monitor/orderflow_monitor.py` (authenticated host caller, Phase 3.1).

## 5. Read-surface consolidation (Debt Map C4 / pass 10 — bounded)

Both worker-plane `read_state` paths now delegate to
`runtime/read_paths.py` and the shared projection in
`worker_plane/tools.py`; `interaction_plane/reads.py` already reads through
`read_paths` and the worker tools. The remaining operator-ledger and
worker-projection shapes are distinct contracts (not duplicated logic) and
are intentionally preserved.

## 6. Deferred / not touched

- Failure-substrate retirement remains deferred as in Pass 1.
- `ARCHITECTURE.md` historical prose refresh (Debt Map C7) is docs-only and
  deferred.
- Phase 3.4: only 34-0/34-1 are in scope for the next step; 34-2 onward is
  untouched.
