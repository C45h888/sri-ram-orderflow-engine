# Hermes migration baseline — Stages 0 and 1

**Scope:** Repository baseline and isolated rehearsal, not a production
inventory or deployment sign-off. Pre-change source: `14bd18caf350`.
See the [delivery plan](HERMES_MIGRATION_PLAN.md) and
[target contract](HERMES_MIGRATION_CONTRACT.md).

**Handoff note:** Stages 0–2 evidence below is historical baseline context.
Phase 3-1 store access and Phase 3-2 read-only calculator/tool wiring are
now implemented in source and isolated-qualified; see
[HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md) for the
remaining staging, real model-call qualification and production gates.

## Stage 0 — What we confirmed

### Callers and compatibility to retain

| Checked-in surface | Baseline behavior | Deployment verification |
|---|---|---|
| [`./nooa`](../nooa), [`nooa-market`](../pyproject.toml#L24-L25), [one-shot `ooagent`](../docker-compose.yml#L155-L197) | Mount the `market` commands. New inference and exact archive commands are distinct from bounded Hermes reads. Keep all three entry points in Stage 1. | Confirm actual jobs, owners, invocations, flags and required stdout/exit behavior. In particular, ask who consumes exact stored `inference answer/read --run-id` output. |
| [`market microstructure fit/evidence`](../market_service/commands/nooa_cli_ext.py#L645-L797) | Fits publish Postgres-first, then Redis `micro.evidence`; exact `--evidence-id` misses do not substitute latest. This is an operator path, not part of the worker cadence. | Identify the publishing owner and schedule. Count eligible prior blocks, not simply stored fit rows. |
| [`market poller`, `substrate invoke`, store/telemetry and target verbs](../market_service/commands/nooa_cli_ext.py) | Mix of read, control, write and offline operations. REST overrides don't change the configured WebSocket capture scope. No commands move yet. | Identify scripts using these controls, and which target/archive exports must stay readable. |
| [`deploy-vps.sh`](../scripts/deploy-vps.sh#L39-L59) | Builds and starts calculation/analysis and checks worker health and a dispatch-ticket shape; not a NOOA CLI caller or a freshness check. | Does not establish what external CI, cron, systemd or runbooks actually invoke. |

### Reproduced dependency failures before changing code

With `market_service.nooa_harness` unimportable in a clean subprocess:

- **Both** worker manifest builders fail via `governance.manifest` →
  `calculations.composition` → the old validator module. Disabling governance
  would hide this, not fix it.
- The poller's derivative warm-up logs `ModuleNotFoundError`, returns
  normally, and makes **no** `derivatives.latest` publication. Raw poller
  liveness is not a substitute for checking that the cache advances.

### Measured pre-change baseline

**300 regression tests passed** on Python 3.12.16 in an isolated container
using the committed tree and no model credentials. The same command can be
run in a Python 3.12 environment with the repository dependencies:

```sh
python -m unittest tests.test_plane_governance tests.test_poller_derivative_warm \
  tests.test_substrate_graph tests.test_calc_control_plane tests.test_probe_surface \
  tests.test_probe_tools tests.test_market_plugin tests.test_hermes_profile \
  tests.test_scenario tests.test_nooa_cli_mount
```

The [existing scenario fixtures](../tests/test_scenario.py#L43-L134) pin
the market math independently of model prose: 50 ticks and 50,000 required
OFI with 61 usable windows in the upside case, a genuine zero for an eligible
downside sample, explicit refusal for thin history, and exclusion of degraded
windows. Stage 1 changes neither method nor eligibility policy.

A separate **local** rehearsal used real Redis and migrated Postgres on an
internal Docker network with temporary storage and no host ports. It ran
the real REST poller and derivative warm loop against fixture Binance HTTP
responses, the governed `tape`/`oi` calculation and `regime` analysis loops,
and the real `market_read` plugin handler against the embedded probe.
Postgres strict writes were on. The normal source tree had OOAgent available,
but no OOAgent process, model call, real exchange request, or deployment
volume was involved. The fixture used one REST symbol (`SOLUSDT`) and 1s
poll/derivative intervals; it did **not** emulate live WebSocket capture.

| Observation | Pre-change fixture result |
|---|---|
| Publish advancement across two fixture phases | Raw **+4,032 ms**, derivatives **+4,024 ms**, tape **+4,156 ms**, OI **+4,906 ms**, regime **+4,054 ms** (payload timestamp deltas, not latency) |
| Data parity anchors | Futures buy share `0.5` → `0.037037…`; OI `1050.0`; regime `CHOP / RANGE` → `TREND-DOWN (short build confirmed)`; derivative schema `1` and worker schema `2` |
| Worker governance and durability | Both `/health` responses reported healthy workers and live governors; the published tape matched a Postgres row; 3 tape rows during the run |
| Consumer groups | `substrate:oi:SOLUSDT`, `substrate:tape:SOLUSDT`, `analysis:regime:SOLUSDT`; lag `0` at the sampled endpoints |
| Probe | 12 successful `market_read` calls returning the Redis regime; local sample p95 **8.03 ms** (not a deployment target) |

The default raw-retention budget warning was present before the change. The
poller estimated about 1,200 MB from its max-entry guard against a Redis
maximum of about 1,468 MB; this is a guard estimate, not measured consumption.
Stage 1 does not tune retention, memory or cadence.

## Operator evidence still needed before deployment sign-off

| Owner check | What to attach to the release record |
|---|---|
| Real caller and archive inventory | Job owner, invocation, cadence, output and replacement for each confirmed caller; fit publication owner; any exact-archive requirement. “No in-repo scheduler found” is not proof there are no scheduled callers. |
| Deployed health and load | Pinned build IDs, governor and strict-PG settings, actual selected workers, age and advancement over several normal refresh cycles, worker heartbeats/group lag, governance findings, probe p95 and store load. Agree on tolerances against an actual deployment sample. |
| WebSocket continuity | Record configured WS pair separately from active REST symbols; measure oldest retained versus oldest provably contiguous tape, missing transition predecessors, gaps, applicable row caps and usable windows. A green REST fixture or an entry cap does not prove live tape coverage. |
| Rollback | Identify the release owner and the previous image/config needed to roll back the extraction without modifying store volumes. Keep credential values out of evidence. |

## Stage 1 — Acceptance against the baseline

### Change surface

- [`calculations/adapter_contracts.py`](../market_service/calculations/adapter_contracts.py)
  owns the existing adapter validators and `ContractViolation`.
  [`calculations/composition.py`](../market_service/calculations/composition.py)
  imports them there, so both governors can load the same substrate graph
  without OOAgent.
- [`clients/binance_derivatives.py`](../market_service/clients/binance_derivatives.py)
  owns the existing Binance fetch and macro symbol list. The
  [poller warm-up](../market_service/poller.py#L549-L571) calls it directly.
  Endpoint arguments, cross-asset defaults, missing-field behavior, Redis
  publication, refresh schedule and cache rules are unchanged. The warning
  for an individual failed endpoint now comes from the new module's logger.
- The old [`contracts`](../market_service/nooa_harness/contracts.py) and
  [`pipeline_interpretation`](../market_service/nooa_harness/pipeline_interpretation.py)
  import paths re-export the same implementations. The OOAgent package,
  operator commands, Hermes tools, Compose settings, credentials, ACLs,
  schemas and market math are unchanged.

### Verified locally

- **303 tests passed** on Python 3.12.16: the Stage 0 command plus
  `tests.test_stage1_data_plane` and the new cross-asset case in
  `tests.test_poller_derivative_warm`. Coverage includes a fresh process that
  blocks the legacy package before building both enabled governors and checks
  a real warm-up call against fake Binance endpoints, including a null on
  partial failure. The old CLI mount passed in the normal tree; offline
  help also loaded through `./nooa`, the Compose entry module, and the
  callable configured for `nooa-market`.
- All **14 calculation and 9 analysis manifests** serialized identically to
  the baseline with the legacy package blocked on the candidate. The moved
  validator and derivative function definitions match the baseline AST when
  docstrings are excluded.

The candidate repeated the REST-only rehearsal in a checkout that omitted
`market_service/nooa_harness` entirely; import discovery confirmed it was
absent. It matched the Stage 0 values, schemas, groups and sampled lag. Raw,
derivatives, tape, OI and regime advanced by **4,015 / 4,015 / 4,163 / 4,901 /
4,057 ms**, respectively. There were 3 durable calculation tape rows, and
all 12 `market_read` calls succeeded (local sample p95 **6.23 ms**).

A second isolated fixture exercised the Compose poller entry point
(`market_service.ingest`) with a local futures depth WebSocket and a fixture
bootstrap snapshot, using the same disposable real stores and worker loops.
Both the baseline and the OOAgent-free candidate showed advancing worker
heartbeats, `tape` allowed at `pg_write`, `regime` allowed at `publish`, and
17 durable WebSocket events at the sampled capture heartbeat without a
reported gap or tape write error. Both returned the same buy share and OI
and moved from `ABSORPTION / SQUEEZE` to `TREND-DOWN (short build confirmed)`
on that fixture. This checks local wiring and persistence, not live capture
coverage, deployment latency or production readiness.

No deployment was performed. Stage 1 rollback is the previous application
image; the extraction does not require rolling back data. See the operator
checks above before proceeding to a deployment decision.
