# Hermes migration delivery plan

This is the implementation and sign-off plan for the
[target contract](HERMES_MIGRATION_CONTRACT.md), not a claim about what is
deployed. [Runtime Conformity](RUNTIME_CONFORMITY.md) describes the current
split. The [Stage 0–1 evidence record](HERMES_MIGRATION_BASELINE.md) separates
local acceptance results from open operator and production checks. The
[Stage 2 runbook](HERMES_MIGRATION_STAGE2.md) covers the repository-side
operator handoff, offline workflow and closed live continuity gate.

**First milestone:** `poller`, `calculation`, `analysis`, and the existing
Hermes `market_read` all keep working with the OOAgent package unavailable to
the data plane. Keep the old one-shot entry points in place while proving
this. The first PR is an extraction, not a Hermes feature release.

The target is **one analyst, not one process**. Workers continue to publish
without chat. Operators retain explicit maintenance and fit publication
commands. Hermes reads published facts through `market_read` and asks a
separate, read-only service for new calculations. It neither changes market
state nor has access to stored agent conclusions. Telegram `compute` remains
isolated derived arithmetic, not a scenario fallback.

## Stage 0 — Establish the evidence for go/no-go

| Record | Collect before the extraction PR lands |
|---|---|
| **Caller and command inventory** | List caller, owner, invocation, flags, JSON/exit behavior, side effects, cadence, replacement and proof. In-repo candidates include [`./nooa`](../nooa), `nooa-market` in [`pyproject.toml`](../pyproject.toml#L24-L25), and [`docker compose run --rm ooagent`](../docker-compose.yml#L155-L197). [`deploy-vps.sh`](../scripts/deploy-vps.sh#L39-L59) checks the worker planes on hard-coded ports; it is not an OOAgent caller or proof of freshness. Verify external cron, systemd, CI, scripts and runbooks with their owners. Stale README examples are not evidence of usage. Confirm who publishes fits and whether exact historical answers are still consumed. |
| **Live data-plane baseline** | Record release SHA/images, selected workers, governors/strict-PG settings, and **separately** REST poll scope and WS capture scope. Track age and advancement of `raw.latest`, `derivatives.latest`, and eligible substrate and analysis outputs, plus heartbeats, consumer-group lag, governance findings, probe p95 latency and shared-store load. Observe multiple derivative refreshes and the representative worker cadences, not just `/health`. Agree on acceptable age/lag/latency and load ceilings before comparing the candidate. |
| **Coverage baseline** | At representative event rates, measure oldest retrievable quote versus oldest **quality-proven contiguous** tape, missing transition predecessors, source lag/caps and usable closed windows per captured pair. Record fit cadence and eligible prior blocks. Raw REST retention, a Redis `MAXLEN` setting, and rows in Postgres are not evidence of exact WS history. |
| **Frozen parity fixtures** | Save scope, effective request, fixed clock, tick, ordered events, quality spans, source cutoffs and fit inputs. Record expected math, counts, status and nulls, not model prose. Start with [scenario math](../tests/test_scenario.py), [frozen tape](../tests/test_cycle_frozen_tape.py), [causal forward replay](../tests/test_causal_forward_replay.py) and [runtime stability](../tests/test_runtime_stability.py). Include a success and stale, gap, thin-window and missing-prior cases. |
| **Rollback inputs** | Identify the rollback owner and keep known-good image digests, Compose/profile and compatible credential bindings in the release record (no secret values in fixtures or logs). Use a separate rehearsal project with disposable or sanitized stores; leave production volumes alone. |

The operator and market-method owners sign off on the command dispositions,
baseline tolerances and parity matrix. Identify each change as **same math**,
**stricter eligibility/coverage** or **deliberate versioned method change**.
Do not use an old run's prose as a numeric oracle or count a blank dependency
inventory as “no callers.”

## Stage 1 — First PR: remove two dependencies, preserve behavior

| Commit | Change | What must stay the same |
|---|---|---|
| **1. Neutral adapter validators** | Move the implementation from [`nooa_harness/contracts.py`](../market_service/nooa_harness/contracts.py) to [`calculations/adapter_contracts.py`](../market_service/calculations/adapter_contracts.py). Point [`composition.py`](../market_service/calculations/composition.py) at it. Keep a legacy re-export; one implementation and one `ContractViolation` type. Both governor manifests load `composition.SUBSTRATE_GRAPH` via [`governance/manifest.py`](../market_service/governance/manifest.py#L111-L157). | Conversion rules, errors, section bindings, manifest contents and worker payload shapes. Don't move or redesign the manifests as part of this fix. |
| **2. Neutral derivative fetcher** | Move `fetch_derivative_evidence` and its local helpers from [`pipeline_interpretation.py`](../market_service/nooa_harness/pipeline_interpretation.py) to [`clients/binance_derivatives.py`](../market_service/clients/binance_derivatives.py). Leave the cache contract in `runtime/derivatives.py`; re-export the fetcher from the old module while needed. Point [`_warm_one_symbol`](../market_service/poller.py#L549-L571) and [its mock points](../tests/test_poller_derivative_warm.py) at the neutral path. | Endpoint arguments, optional cross-asset inputs, per-endpoint failure/null behavior, derivative payloads and refresh cadence. `_warm_one_symbol` logs and swallows failures, so a healthy raw poller does **not** prove derivatives work. |

**PR checklist:**

1. Compare manifests, derivative payloads and worker contracts on the same
   inputs. Run the governor, derivative warm-up, probe and control tests in
   the existing Python 3.12 test environment:

   ```sh
   python -m pytest -q tests/test_plane_governance.py tests/test_poller_derivative_warm.py \
     tests/test_probe_surface.py tests/test_calc_control_plane.py
   ```

2. In a separate smoke process/image, make `market_service.nooa_harness`
   unimportable. Boot `poller`, `calculation` and `analysis` with both governors
   on and without provider credentials. An idle `ooagent` container is not
   enough: the shared image still copies the old package. In the Stage 1
   baseline the pytest fixture imported the engine during collection; 2A
   [now resets only the already-loaded legacy module](../tests/conftest.py).
   The [Stage 1 regression guard](../tests/test_stage1_data_plane.py) also
   checks governor construction and derivative publication in a fresh process.
3. Over repeat refreshes, verify advancing derivative timestamps, eligible
   worker outputs and heartbeats within baseline tolerances, and a successful
   existing probe read. Compare cadence, payload shape and consumer groups;
   raw ingest liveness or an HTTP 200 alone isn't a pass.
4. Verify the existing OOAgent entry points still load on the normal image.
   No new endpoints, ACL or storage changes, provider migration, command
   removal or empirical-method changes in this PR. Rollback is the previous
   app image; no data rollback is required for the extraction.

## Stage 2 — Split operator work from read-only calculations

**2A · Operator handoff (repository cutover).** The
[owner-scoped commands and mapping](HERMES_MIGRATION_STAGE2.md#2a--command-handoff)
are canonical and invoke no NOOA code. The legacy command mount remains
intact for explicit rollback and for unmigrated analyst/maintenance work.
No external caller or deployment has been switched. Keep flags, JSON/nulls
and exits where a real consumer requires them; the new one-namespace probe
is not a drop-in aggregate envelope.

| Keep with | Acceptance evidence |
|---|---|
| `poller` — scope and status | Operator sees REST scope and configured WS capture scope separately. REST `set`/`reset` does not move WS capture. No Hermes control tool. |
| `calculation` — worker invoke, bounded reads, telemetry | [`worker_control`](../market_service/commands/worker_control.py) reaches `calculation-control` on `CALC_CONTROL_PORT` and observes the ticket-allowed resident worker's next normal decision, never a duplicate worker/group or a forced fire. Read-only by default; no rebuild or purge in the cutover. |
| `calculation` — fit publisher | [`fit_evidence`](../market_service/commands/fit_evidence.py) persists PG first, projects `micro.evidence` atomically, and recovers by exact ID without replacing newer projections. `market_read` is unchanged. This operator fit explicitly does not establish continuity or Route B eligibility. |
| Offline target build/score and optional archive viewer | Build against the fixed frame; score only with separate post-anchor tape and retain pending/gap/ambiguous outcomes. Exercise a valid legacy hypothesis export and document how inputs reach the offline command; host files aren't visible to `exec` unless provided. If an archive is needed, read exact stored records/answers, leave a stored null as null, and never call a model or expose archives through Hermes. |

Pass criterion: retained commands work without NOOA or a provider key, using
only the store/control access their operator role already requires. Move the
engine-only test reset out of global collection and prove neutral suites
collect without the old package while legacy tests still run normally.

**2B · Frozen calculation core (offline implementation; isolated qualification
passed).** The market-service-owned registry now covers all 21 operations,
with normalized request variants, content-addressed tape and fit history,
an offline CLI, and a separate midpoint settlement command. See the
[operation matrix and runtime map](HERMES_STAGE2B_RUNTIME_MAP.md) for the
required inputs, gates, source locations, and evidence for each family.

- Validation precedes any input read. Empty or unusable permitted evidence
  is `insufficient`, disallowed work is `refused`, and an operational failure
  is `error`. A measured zero remains distinct from an unavailable metric.
- Replay freezes one scope and exchange-time anchor, with independent source
  cutoffs and a versioned tick. Preserve the closed time grid and quality
  exclusions. In the first OFI case 15m/10s needs at least 19m50s of eligible
  closed intervals (plus boundary coverage and a usable fit); empirical flow
  exceedance is not midpoint-touch probability.
- Named bounded ledger reads use `inserted_at`, not earlier analyst runs or
  latest evidence. Route B requires at least three distinct, quality-proved
  disjoint prior fits and two distinct positive depths. An unavailable Route B
  does not discard a valid Route A result.
- Route C uses bounded native endpoint labels and exact-comparison calibration.
  A bridged horizon is not native evidence. Midpoint formation and later
  settlement stay separate. Statistical nulls and offline abstentions remain
  valid even when the operation is fully implemented.

Gate 0 isolated qualification completed on the fresh candidate image (full
suite, seeded ledger queries, fixture determinism, cap cases, performance and
offline isolation) and is recorded in
[HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md). The running
calculation image, live gate, HTTP and Hermes registration remain unchanged.

**2C · Continuity gate (durable ledger, proof, Hermes context, and Gate 0
qualification implemented; live route closed).** The
[read-only operator report and ingest follow-up](HERMES_MIGRATION_STAGE2.md#2c--continuity-decision)
separate observed retention from verified quality. The [capture transition ledger](../market_service/microstructure/capture.py#L513-L555)
is bounded and its append is best-effort. A latest `running` status or
gap-free durable timestamps do not prove a historical interval was exact.
If the predecessor or continuity cannot be established, keep that coverage
unknown. The tracked ingest follow-up owns verifiable continuity and retention.
The source now adds transactional capture segments/frames/quote provenance
and watermarks, durable quality transitions, a versioned proof verifier,
bounded read-only probe series (`capture_segments`, `capture_frames`,
`capture_transitions`) and the corresponding Hermes runtime/doctrine
context so the model can read and qualify Postgres continuity data without
store credentials. Gate 0 closed the isolated fail/recover rehearsal and the
real pilot-pair measurement (21.7 minutes, ~1.98 events/s, 119 closed 10s
buckets proven, ~0.73 GB projected over the 48h retention horizon); see
[HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md). The
Phase 2C deployment rehearsal then closed 2C-1/2C-2/2C-3 on the deployed
stack: migration-before-grants ordering, image/profile/reader verification,
an advancing watermark, a real restart boundary in the ledger, window-scoped
proof (`capture-continuity-v2`) with per-segment transition reads, enforced
48h retention with a first live prune of 22,012 legacy rows, and an explicit
pilot scope (15m/10s OFI only; fit/distribution windows pinned to the proven
20-minute range; 4h midpoint deferred pending a framing change). Don't gate
offline development on this, but gate *live support* on it. A `4h`
midpoint call needing four disjoint completed paths requires at least 16 hours of
eligible past tape plus boundary coverage; the pilot did not accumulate that
history (and its ~114k quote rows exceed the 50k-row frame cap, so capture
time alone cannot qualify it), so 4h midpoint live advertising
remains explicitly open; the legacy six-hour replay cap cannot support that
call. Phase 3-1 store access and Phase 3-2 calculator/tool wiring are
implemented in source and isolated-qualified. Phase 3-3 pinned staging and
real Hermes CLI/Telegram proof completed on disposable staging on 2026-12-23;
Phase 3-4 34-0 technical scope and 34-1 fixture matrix were captured on
disposable staging on 2026-12-24 (`docs/artifacts/hermes-stage34-20261224134310/`);
34-0 user-authorized role sign-off and 34-1 fixture-contract validation are
recorded there; 34-2/34-3/34-4 staging measurements and rollback/failure
evidence were captured on a fresh current-tree candidate in
`docs/artifacts/hermes-stage34-20261224162049/`. The model-path live `ok`
credential, recorded residual findings (notably the live status-clock race),
production deployment and live admission remain open.

## Stages 3–5 — Pilot, cut over, then retire

### Stage 3 — Prove the new tool path

Follow the [Phase 3-1 store-access runbook](HERMES_STAGE3_1_STORE_ACCESS.md)
for authenticated client migration, optional scenario grants, reader-network
qualification, and auth-compatible rollback. The
[Phase 3-2 calculator runbook](HERMES_STAGE3_2_CALCULATOR.md) documents the
implemented read-only service/tool wiring and its staging gates. These do
not enable the tool in production.

**Current state after Phase 3-3 (2026-12-23):** the Phase 3-1 authentication,
scenario reader roles and opt-in store-reader topology are committed; the
Phase 3-2 live input adapter, `market-scenarios` service, `market_scenario`
client, shared wall route and isolated fixtures are in the tree. Phase 3-3
completed pinned-image builds, disposable four-overlay staging, migration and
grant checks, live topology/ACL proof, real pinned CLI and authorized Telegram
handler calls, independent flag/rollback checks, wall-route proof, shell
checks and Linux sandbox verification. See the
[Phase 3-3 runbook and evidence](HERMES_STAGE3_3_STAGING.md). Phase 3-4 owns
the release matrix, load/failure proof and Stage 3 sign-off. None of this is
a production release record or authority to cut over.

**Remaining Stage 3 checklist (the implementation is not a live release):**

- **3-1 remaining:** pinned-image qualification for Redis and all four
  writers; external Redis-caller inventory/migration (including a compatible
  authenticated retained OOAgent/operator path); staging secret/rotation and
  same-volume restart/rollback proof; target-DB `PUBLIC` TEMP/LO/WAL
  privilege revocation after preserving existing grants; site-specific
  `pg_hba.conf` SCRAM rules for the approved reader subnet and database.
- **3-2/3-3 completed on disposable staging:** fresh pinned candidate images,
  four-overlay staging, migration/grant checks, topology and reader-ACL
  proof, real pinned CLI and authorized Telegram calls, independent
  service/model flags, existing/fresh profile-volume rollback, wall route and
  legacy rollback, shell/sandbox checks and the Hermes-owned credential
  fallback are recorded in the [Phase 3-3 evidence](HERMES_STAGE3_3_STAGING.md).
- **3-4 remaining:** measured freshness, probe p95, store load, wall limits,
  deadline cancellation, release matrix, load/failure proof and operator /
  market-method-owner sign-off.
- **Then (outside Stage 3 implementation):** Stage 4 staging/cutover
  rehearsal with OOAgent disabled and same-volume rollback, followed by
  Stage 5 retirement after operator acceptance. No production cutover is
  authorized by this handoff.

### Phase 3-3 (completed) and Phase 3-4 (remaining) — Stage 3 work packages

The earlier text grouped these under Stage 3 items 2–3. They are labelled
here explicitly for handoff. **Phase 3-3 is complete on disposable staging**
(2026-12-23); **Phase 3-4 is not started** and remains the release-matrix,
load/failure proof and Stage 3 sign-off gate.

**Base-contract alignment:** the authoritative
[migration contract](HERMES_MIGRATION_CONTRACT.md#9-delivery-sequence-gates-and-rollback)
does not define Phase 3-3/3-4; it defines Stages 0–5. All remaining Hermes
tool additions and the §7 registry dispositions remain Stage 3
implementation work, completed incrementally before cutover. Stage 4 is
the OOAgent-disabled cutover rehearsal/traffic switch; Stage 5 deletes the
old runtime and fallback completely. The 3-3/3-4 labels below are only
handoff subdivisions of Stage 3 release qualification.

#### Phase 3-3 — Pinned staging deployment and real Hermes tool proof

The executable work-surface map, staging tool, and operator sequence are in
the [Phase 3-3 runbook](HERMES_STAGE3_3_STAGING.md). Repository integration
(`RUNTIME_ENV_FILE` isolation, the Hermes-owned credential fallback, staging
preflight, and shell-check staging flags) is in place, and the disposable
staging execution completed all packages 33-0 through 33-9. Sanitized
evidence is in `docs/artifacts/hermes-stage33-20261223164227/`. Production
enablement and cutover remain out of scope.

- Build fresh pinned images for Redis, all four writers, the
  `market-scenarios` service and Hermes, with the Hermes base pinned by
  digest and provenance recorded. Do not use the moving `:latest` default
  as release evidence.
- Start an explicit disposable staging Compose project with all four
  overlays, synthetic file-backed secrets and disposable volumes. Run the
  migration/grant order (`db-init`, grant prerequisites, `scenario-db-init`)
  and verify service health, toolplane-only HTTP binding, no published port,
  no default-network membership and no writer credentials.
- Prove real pinned Hermes CLI and authorized Telegram model calls using the
  generated schema and actual handler execution. Test `market_scenario`
  with `SCENARIO_SERVICE_ENABLED` and `MARKET_SCENARIO_ENABLED` independently
  on/off, existing-profile-volume and fresh-volume rollback, absence from
  both catalogs when off, unchanged `market_read`, and `wall_analysis`
  through `/v1/market/wall` plus the legacy rollback path.
- Run the current `hermes_shell_check`, Linux sandbox tests and the
  Hermes-owned credential/fallback item from Stage 3 item 2. Record exact
  image IDs, commands, observed behavior and failures.

#### Phase 3-4 — Release matrix, load proof and Stage 3 sign-off

The executable work-package plan, acceptance gates and sign-off sequence are
in the [Phase 3-4 release runbook](HERMES_STAGE3_4_RELEASE.md).

- Close the release matrix for the approved `ofi_exceedance` pilot:
  owner, surface, method/policy versions, `SOLUSDT/futures`, `15m/10s`,
  `20m` windows, success and qualified-null/refusal fixtures, and explicit
  status for all unapproved operations/horizons (not enabled).
- Measure real response latency, CPU/memory, store load, probe p95, worker
  freshness/group health and wall-route limits over representative cadences.
  Choose and document any operation-specific/configurable limits from
  measurements; do not add a blanket queue/concurrency cap. Verify deadline
  cancellation and saturated/outage behavior.
- Exercise the staging failure matrix: stale status/anchor, open gap,
  non-exact quality, missing/capped source, wrong pair/horizon/window,
  malformed/oversized request, tampered response, service timeout/outage,
  and read-tool regression. Confirm stable reason codes, no `compute`
  fallback, no writes/groups, no closed-data reads and no credential leak.
- Record rollback artifacts and an auth-compatible legacy/OOAgent binding,
  secret rotation/recreate evidence, same-volume rollback proof, and
  operator plus market-method-owner sign-off. Only after this sign-off may
  the team enter Stage 4 staging/cutover rehearsal with OOAgent disabled;
  Stage 5 retirement follows acceptance. Phase 3-4 itself does not
  authorize a production deployment.

1. **Prerequisites before enabling the pilot.** Land Redis authentication
   and scoped grants separately from adding the reader network. The previous
   prefix-wide probe ACL did not close the default user; the new base store
   must reject unauthenticated connections from first listen. Rehearse authenticated writers,
   healthchecks, probe, local retention, migration clients and rollback.
   Run `market-scenarios` only on `toolplane` and an internal store-reader
   network with Redis/Postgres; bind HTTP only on `toolplane`, no published
   port. Grant operation-scoped reader access with [Postgres privilege
   checks](../db/reader_role.sql#L26-L53); no writer env, model secret, egress,
   worker control or shared writable volume. In deployed staging tests, deny
   unauthenticated access, writes and reads of all closed data. Prove the
   typed path neither publishes nor consumes worker groups. Give Hermes only
   the scenario URL, not store credentials or network membership; leave the
   probe and `calculation-control` split intact.
2. **Ship one disabled-by-default vertical slice.** Add the separate
   `POST /v1/market/calculate` route and register only the first operation.
   Turn on the service and model registration independently for staging;
   `market_read` must not depend on either switch. Prove `market_scenario`
   from actual CLI and authorized Telegram on the same pinned Hermes
   image/provider and generated schema. Check actual handler calls, not a
   model's claimed tool list. Validate response identity,
   request echo and status, and verify the model receives a complete typed
   payload within the [profile's output limits](../hermes/profile/config.yaml.tmpl#L46-L49).
   Update doctrine when enabling the tool: cite the snapshot, mark results
   expired at delivery as historical, ask on ambiguous intent, and never fall
   back to `compute`.
   Pin the base by digest instead of the current Compose `:latest` default.
   Introduce a Hermes-owned credential (currently bound to `NOOA_API_KEY`)
   with a temporary fallback; update the [shell check](../scripts/hermes_shell_check.sh#L31-L89)
   to verify the exact artifact and make `--no-model` genuinely model-free.
   Verify flag-off with the **existing profile volume** as well as a fresh
   one; the [renderer](../hermes/render.py#L135-L150) overlays plugin files.
   Absence from both tool catalogs is part of rollback proof. Recheck the
   same-turn read gate for Telegram `compute` and run the
   [Linux sandbox tests](../tests/test_compute_sandbox.py) in the built image.
3. **Close the release matrix.** For each contract operation/disposition,
   record owner, surface, method/policy versions, captured scope and supported
   horizon, success or qualified-null fixture, and measured budgets. Enforce
   the existing operation-specific ceilings and measured resource bounds;
   do not add a new blanket queue/concurrency gate merely for the new route.
   Measure per-tool limits (wall analysis may need larger configurable bounds)
   and verify deadline cancellation, and show that a
   saturated queue or a stopped gateway leaves worker freshness, store load
   and probe latency within baseline. A terminal probability needs calibration
   for the exact comparison, displacement, horizon, label version and
   fit/population/split; bridged probabilities stay null. A midpoint target
   remains exploratory and can `abstain`. The OFI pilot is not acceptance of
   the full contract. Any reduced release scope must be explicit and approved
   rather than silently dropping a capability or promising a long horizon.

### Stage 4 — Rehearse and cut over with OOAgent disabled

In a representative Compose project, prove derived worker outputs advance
without analyst traffic, retained operator commands work, typed success and
refusal are honest, and closed data stays closed. Exercise route outage,
off switches and image/config rollback **on the same volumes**, including
the pinned legacy service with the **new** store authentication; don't undo
isolation to make rollback work. If typed results, freshness, maintenance
or isolation regress at cutover, disable the new registration and ingress
first, keep `market_read` and the data plane available, and roll back the
affected image/config as needed. Legacy one-shot reactivation, if needed
during the release window, is operator-only.

### Stage 5 — Remove only after acceptance

Delete the old service, wrappers, package and engine-only tests. Remove
unused dependencies and KB from the build, and declare dependencies that
surviving commands or tests previously received via NOOA. Rehearse a clean
build and boot without the old package or SDK. Remove the credential fallback
after CLI, Telegram and shell checks pass with only the new binding. Update
current runtime docs and the runbook. Retain historical records, telemetry
and rollback artifacts through the agreed window. No legacy table, key or
volume cleanup in this migration.

## Decisions to make now

| Decision | Recommended starting position |
|---|---|
| First deliverable | Approve Stage 0 and the Stage 1 extraction. No tool release or runtime deletion until its governed smoke passes. |
| Fit publisher and command compatibility | Name an operator owner and confirm real consumers, including any archived-answer automation. Keep the exact evidence lookup; retain a read-only archive viewer only if needed. |
| Pilot scope and release budgets | Choose one measured WS-captured pair and the `15m` OFI success case. Approve freshness, continuity, resource and expiry gates before enabling; keep unsupported/insufficient cases visible and distinct. |
| Cutover authority and scope | Assign the operator who can disable/roll back and the market-method owner who approves version changes and withheld results. A successful demo does not authorize retiring the old runtime. |
