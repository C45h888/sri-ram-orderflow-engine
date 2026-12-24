# Command-Plane Audit — `market_service/commands/`

Status: audit of record for the operator/CLI plane. Companion documents:
`CONSOLIDATION_DEBT_MAP.md` (whole-repo debt), `PASS_1_EXECUTION.md`,
`PASS_2_EXECUTION.md` (execution logs), `00_ground_truth_reachability.md`.

Scope: the 21 modules of `market_service/commands/` (20 command modules +
`__init__.py`), 4,116 LOC. Method: full read of every module, AST import-graph
reachability seeded from every real entrypoint, symbol-level cross-reference
against every `.py/.md/.yml/.sh/.toml/.sql/.json` in the tree, and a
pytest gate run in the Python 3.12 container image.

Every claim below carries a `path:line` citation or a command-verifiable grep.

---

## 1. Headline — the debt is not "too many files", it is "semantics in the wrong file"

The plane holds **four different kinds of module** in one flat package:

| kind | modules | LOC |
|---|---|---|
| click group monolith | `nooa_cli_ext.py` — 11 surfaces, 33 commands | 1,195 |
| click mount / console entry | `nooa_cli.py` | 115 |
| **services wearing a command name** | `telemetry.py`, `fit_evidence.py`, `target.py`, `capture_coverage.py` | 1,330 |
| argparse operator front-ends + role helpers | the remaining 14 | ~1,476 |

Four distinct defects follow from that mix:

| # | defect | severity |
|---|---|---|
| **D1** | **The runtime imports the CLI.** `runtime/scenario_inputs.py:406,414,632` imports `verify_reader_connection`, `reader_password`, `PASSWORD_ENV`, `PASSWORD_FILE_ENV` from `commands/scenario_reader_role.py`. The command owns the runtime's credential policy, role name, pilot scope and boundary-verification SQL. | **high** |
| **D2** | **Two implementations of one operation, with divergent semantics** — the microstructure fit (`nooa_cli_ext.py:690-771` vs `fit_evidence.py:191-391`: different `evidence_id`, one write unguarded), the target build/score (`nooa_cli_ext.py:1033-1080` loose vs `target.py:72-192` strict), the evidence read (twice inside `nooa_cli_ext.py`, once more in `fit_evidence.py`), the poller scope (`poller_control.py` vs the click `poller` group). | **high** |
| **D3** | **Command-local copies of runtime-owned vocabulary**: horizons ×3, fit intervals/windows ×2, capture-state tuples ×3, telemetry planes ×2, telemetry owners ×1 (drifted), memory kinds ×1, Redis URL/prefix ×2, control-plane URL ×2, transition limit ×2, status-stale ms ×2, manifest domains ×1. | **med–high** |
| **D4** | **Reachability**: 4 of 20 modules are real process entrypoints, 4 are import-reachable, **13 are documentation-only** (each has a `__main__` guard and a documented operator invocation, but no compose service, console script, script or prod import reaches them). | fact, not debt |

The remediation rule the rest of this document applies:

> **A piece of logic lives in exactly one module: the module that owns the state it
> touches and the vocabulary it speaks.** The CLI may parse argv, call one
> service, translate a domain error into an exit code, and print. Nothing else.

---

## 2. Reachability map (AST import graph, seeded from every entrypoint)

| module | LOC | reached by | class |
|---|---|---|---|
| `nooa_cli.py` | 115 | `docker-compose.yml:181` (`ooagent` entrypoint), `pyproject.toml:25` (`nooa-market`), `nooa:25` (repo launcher) | **entrypoint** |
| `reader_role.py` | 95 | `docker-compose.yml:92` (`db-init` command) | **entrypoint** |
| `scenario_reader_role.py` | 308 | `docker-compose.scenario-grants.yml:16` (`scenario-db-init`) | **entrypoint** |
| `scenario_server.py` | 227 | `docker-compose.scenario-service.yml:13` (`market-scenarios`) | **entrypoint** |
| `nooa_cli_ext.py` | 1,195 | `nooa_cli.py:37` (import-time mount) | imported |
| `telemetry.py` | 150 | `nooa_cli_ext.py:1163,1187`; `operator_inspect.py:36` | imported |
| `probe_server.py` | 98 | `substrate_worker/dain_container.py:269` (`create_app` inside the live `calculation` container) | imported |
| `__init__.py` | 0 | implicit | imported |
| `health.py` | 32 | `README.md:253,283` | doc-only |
| `run_all.py` | 59 | `README.md:81,83`; `manifest.py:12` | doc-only |
| `probe_cli.py` | 103 | `README.md:131`; `docs/HERMES_MIGRATION_STAGE2.md:60,77` | doc-only |
| `probe_schema.py` | 67 | `docs/HERMES_RUNTIME_INTEGRATION.md:504`; drift guard `tests/test_market_plugin.py:58` | doc-only |
| `worker_control.py` | 57 | `README.md:134`; `docs/HERMES_MIGRATION_STAGE2.md:64` | doc-only |
| `operator_inspect.py` | 90 | `ARCHITECTURE.md:265`; `docs/HERMES_MIGRATION_STAGE2.md:62` | doc-only |
| `run_archive.py` | 55 | `docs/HERMES_MIGRATION_STAGE2.md:45,54` | doc-only |
| `calculate.py` | 62 | `README.md:143`; `docs/HERMES_STAGE2B_RUNTIME_MAP.md:20` | doc-only |
| `target.py` | 303 | `docs/HERMES_MIGRATION_STAGE2.md:102,105` | doc-only |
| `capture_coverage.py` | 360 | `docs/HERMES_MIGRATION_STAGE2.md:139` | doc-only |
| `redis_acl_manifest.py` | 39 | `docs/HERMES_STAGE3_1_STORE_ACCESS.md:231` | doc-only |
| `fit_evidence.py` | 517 | `docs/HERMES_MIGRATION_STAGE2.md:70,72,75` | doc-only |
| `poller_control.py` | 184 | `README.md:130`; `docs/HERMES_MIGRATION_STAGE2.md:59` | doc-only |

**Tally:** 4 entrypoint · 4 imported · 13 doc-only · 0 unreachable.

The 13 doc-only modules are **not** dead code: they are the documented manual
operator surface (`docker compose exec … python -m market_service.commands.X`)
named in the Stage-2/3 migration runbooks. They are *unreached by an automated
path*, which is a different statement.

Negative findings (searched, nothing found): zero `market_service.commands`
references in `scripts/` (8 files), all 4 Dockerfiles, `docker-redis/redis-entrypoint.sh`,
`hermes/entrypoint.sh`, `hermes/plugins/`, `hermes/compute/`, or any compose
`healthcheck:` block. No CI/task-runner config exists in the tree.

Advertised-but-nonexistent modules (stale references, not broken paths):
`commands.harness` (`README.md:40,62,66,70,77`; `nooa_cli.py:18` says it "was
pruned"), `commands.snapshot`, `commands.collate`, `commands.memory`
(`tests/test_plane_abe_contracts.py:430-433` **asserts** this one must not exist).

---

## 3. D1 — the inverted dependency (high)

```
market_service/runtime/scenario_inputs.py:406   from market_service.commands.scenario_reader_role import verify_reader_connection
market_service/runtime/scenario_inputs.py:414   from market_service.commands.scenario_reader_role import verify_reader_connection
market_service/runtime/scenario_inputs.py:632   from market_service.commands.scenario_reader_role import (PASSWORD_FILE_ENV, PASSWORD_ENV, reader_password)
```

The scenario service's startup gate and its credential policy live in a
command file, so a CLI defines runtime semantics (role name, pilot scope,
password rules, boundary SQL) that the runtime then obeys. The pilot identity
is declared **twice**:
`commands/scenario_reader_role.py:30` `PILOT_SCOPE = Scope("SOLUSDT", "futures")`
and `market_calculation/live_tools.py:5` `PILOT_SCOPE = Scope("SOLUSDT", "futures")`.

**Fix:** move the role/credential/boundary surface to a runtime module
(`market_service/runtime/scenario_role.py`), have the runtime import *that*, and
let the command be a front-end over it.

---

## 4. D2 — duplicated semantics (high)

### 4.1 Two microstructure fit pipelines

| | click `market microstructure fit` | operator `fit_evidence fit` |
|---|---|---|
| capture gate | inline tuple `nooa_cli_ext.py:704` | `_ESTABLISHED_CAPTURE_STATES` `fit_evidence.py:40` |
| degraded spans | **not computed** (`nooa_cli_ext.py:729`) | computed + passed (`fit_evidence.py:259-261`) |
| `fit_config` | no `fit_policy_version` (`nooa_cli_ext.py:735-738`) | includes it (`fit_evidence.py:274-276`) |
| ⇒ `evidence_id` | `ev-{hash(intervals, cfg)[:16]}` — **different id for the same intervals** | same formula, different config |
| Redis write | plain `publish` (SET) `nooa_cli_ext.py:761` | compare-and-set Lua `fit_evidence.py:288-349` (refuses to clobber a newer window) |

Two writers, one key, no shared ordering rule.

### 4.2 Two target-document validators

`commands/target.py:72-192` is strict (rejects non-finite numbers, enforces
`horizon ∈ HORIZON_NAMES`, checks scope match, validates quotes, rejects
duplicate JSON keys). `nooa_cli_ext.py:1033-1080` is loose (no scope-match
gate, no quote validation, no horizon check, no duplicate-key rejection) and
also omits the `publication_time_source` patch that `target.py:250-252`
applies. **The same offline score is produced differently by two CLIs.**

### 4.3 The evidence read is implemented three times

`nooa_cli_ext.py:792-797` (`micro evidence`), `nooa_cli_ext.py:829-833`
(`micro interpret` — byte-identical block), and `fit_evidence.py:322-331` +
`:443-454` (the only copy with a `--redis-fallback` gate).

### 4.4 The control-plane URL is resolved twice, differently

```
commands/worker_control.py:17-25     CALC_CONTROL_BIND_HOST / CALC_CONTROL_PORT → http://calculation-control:8041
substrate_worker/control_client.py:54-56  control_base_url() → CALC_CONTROL_URL or http://calculation:8041
```

`nooa_cli_ext.py:373-374` uses the runtime resolver; `worker_control.py:45-47`
does not, so `CALC_CONTROL_URL` is silently ignored by one of the two entry
points to the same plane.

---

## 5. D3 — command-local copies of runtime vocabulary

| literal | where | owner |
|---|---|---|
| `("15m","1h","4h")` | `nooa_cli_ext.py:441,896,1094` | `runtime/horizons.py:65` `HORIZON_NAMES` |
| `(10,15,30)` intervals | `nooa_cli_ext.py:589`, `fit_evidence.py:32`, `capture_coverage.py:250` | `microstructure/continuity.py:19` `INTERVAL_SECONDS` |
| `(15,30,60)` windows | `nooa_cli_ext.py:590`, `fit_evidence.py:33` | one fit-window registry |
| capture-state tuples | `nooa_cli_ext.py:704`, `fit_evidence.py:40-41` | `microstructure/capture.py:33-35` `STATUS_TRANSITIONS` |
| `("observation","hypothesis","note","fact")` | `nooa_cli_ext.py:414` | `nooa_harness/memory.py:342-343` (`AGENT_WRITABLE_KINDS` / `RESERVED_KINDS`) |
| telemetry planes | `nooa_cli_ext.py:1146-1148`, `operator_inspect.py:67` | `telemetry_kernel/contracts.py:32-45` |
| telemetry owners | `telemetry.py:40-47` (drifted: misses `narration_transport`; `KNOWN_OWNERS` referenced nowhere) | `telemetry_kernel/contracts.py:50-75` |
| `MAX_EVENTS = 500`, `retries=1` | `telemetry.py:48,69` | `telemetry_kernel/store.py:222` (10 000), `telemetry_kernel/kernel.py:31` (3) |
| `redis://market_writer@redis:6379/0`, `marketflow` | `fit_evidence.py:413-414`, `poller_control.py:103-104` | `config.py:205,228` (`Settings`) |
| `TRANSITION_LIMIT = 512` | `capture_coverage.py:24`, `scenario_inputs.py:55` | `microstructure/continuity.py:31` `DEFAULT_POLICY.max_transition_history` |
| `STATUS_STALE_MS = 12_000` | `capture_coverage.py:29`, `scenario_inputs.py:54` | one owner (`config.py:148` / `capture.py:164`) |
| domain strings | `run_all.py:14-19,36` | `market_service/manifest.py:24-28` `DOMAIN_*` / `DOMAINS` |
| `PILOT_SCOPE` | `scenario_reader_role.py:30` | `market_calculation/live_tools.py:5` |
| probe param bounds | `probe_cli.py:34-58` | `runtime/surface.py:354-448`, `runtime/probe.py:47-51` |
| `SCHEMA_VERSION = 1` | `scenario_server.py:41`, `target.py:152` | `market_calculation/contracts.py:14` |

Two of these are **live defects**, not just duplication:

* `nooa_cli_ext.py:677-688` catches `KeyError` from `resolve_tick_size` and
  substitutes `Decimal("0")`. `microstructure/tick.py:43-52` deliberately
  raises "never default". The user is then told to "pass `--tick-size`
  explicitly" — but any value fails the `!= 0` comparison, so the instruction
  is unreachable and the real cause is misreported as a tick mismatch.
* `run_all.py:12-19` maps the manifest key `substrates`
  (`market_service.calculations.substrates`) to domain `"analysis"`, while
  `manifest.py:15-19` documents it as **calculation** ("pure math over
  normalized inputs").

---

## 6. D4 — dead code and stale contracts in the plane

| item | location | note |
|---|---|---|
| `_parse_duration_ms` | `nooa_cli_ext.py:602-617` | no caller anywhere in the tree (grep: 1 hit = its own definition) |
| `KNOWN_OWNERS` | `telemetry.py:44-47` | referenced nowhere |
| stale registration contract | `nooa_cli_ext.py:12-16,159` | documents `market_service/commands/nooa_cli_install.py`, which **does not exist**; the live mount is the import-time attach at `nooa_cli.py:37-40`, and `tests/test_nooa_cli_mount.py:51-58` **forbids** re-creating a file shim in the `nooa_cli` package |
| stale audit docs | `PASS_1_EXECUTION.md:73`; `00_ground_truth_reachability.md:61-68,85` | describe a `commands/telemetry.py` with a `__main__` block (it has none) and "7 files, 1824 LOC" (it is 8 files / 2,188 LOC) |

---

## 7. Test pins that constrain the split

The refactor must not break these (full map in the execution log):

| pin | location |
|---|---|
| root `market` group + **exact** subcommand set `{read, scope, memory, microstructure, inference, substrate-read, substrate, telemetry, store, poller, target}` | `tests/test_nooa_cli_mount.py:44-49` |
| `market_service.commands.memory` **must not exist** | `tests/test_plane_abe_contracts.py:430-433` |
| source-text scan of the file `market_service/commands/nooa_cli_ext.py` for literal identity defaults | `tests/test_identity_scope.py:127-133` |
| source-text scan of the file `market_service/commands/telemetry.py` for canonical keyspace markers | `tests/test_telemetry_kernel.py:377-392` |
| patched internals: `nooa_cli_ext._load_run_record`, `._settings`, `.PostgresRuntimeStore`, `.RedisRuntimeStore`; `fit_evidence._publication_result`, `._COMPARE_AND_PROJECT`, `._open_redis`, `._open_postgres`, `.EVENT_LIMIT`; `capture_coverage._summarize_capture`, `._summarize_durable`, `.inspect_coverage`; `telemetry.MAX_EVENTS`, `.PostgresRuntimeStore`; `run_archive.read_archive`; `scenario_reader_role.{capture_scope,reader_password,provision,verify_reader_connection,PILOT_SCOPE,…}` | the `tests/test_stage2_*`, `tests/test_answer_surface.py`, `tests/test_scenario_pg_role.py` files |

**Consequence:** the split must keep `nooa_cli_ext.py` and `telemetry.py` as
**importable compatibility modules** at their current paths, and the CLI layer
must keep its module-level names (`_settings`, `PostgresRuntimeStore`,
`RedisRuntimeStore`, `_load_run_record`, `_open_redis`, …) so that patching
them still reaches the code under test.

---

## 8. Target layout

```
market_service/commands/
  __init__.py          # package docstring only
  nooa_cli.py          # console entry (unchanged)
  nooa_cli_ext.py      # COMPAT SHIM: re-exports command, memory_group, _load_run_record, _settings, …
  cli/                 # thin click front-ends, one file per owning module
    _common.py  store.py  poller.py  scope.py  read.py  substrate.py
    memory.py   microstructure.py  inference.py  target.py  telemetry.py
  telemetry.py         # COMPAT SHIM → telemetry_kernel/reads.py
  fit_evidence.py      # argparse front → microstructure/fit_service.py
  target.py            # argparse front → microstructure/target_documents.py
  capture_coverage.py  # argparse front → microstructure/continuity.py (+ runtime readers)
  scenario_reader_role.py  # argparse front → runtime/scenario_role.py
  … (unchanged front-ends)
```

Semantics move to their owners:

| owner module | adopts |
|---|---|
| `market_service/runtime/scenario_role.py` | role/credential/boundary policy (`commands/scenario_reader_role.py`) |
| `market_service/runtime/run_records.py` | canonical-output ledger reads (`nooa_cli_ext._load_run_record`, frozen-answer extraction, history) |
| `market_service/runtime/store_admin.py` | namespace inventory + retired-key purge |
| `market_service/microstructure/fit_service.py` | the one fit pipeline (capture gate → replay → evidence → durable insert → projection) |
| `market_service/microstructure/target_documents.py` | the strict tape/hypothesis parsers + build/score |
| `market_service/telemetry_kernel/reads.py` | the telemetry read service (today in `commands/telemetry.py`) |
| `market_service/nooa_harness/memory.py` | operator-writable memory kinds (next to `AGENT_WRITABLE_KINDS`) |

---

## 9. Execution

See `COMMANDS_PLANE_EXECUTION.md` for the landed steps, the pytest gate and the
before/after numbers.
