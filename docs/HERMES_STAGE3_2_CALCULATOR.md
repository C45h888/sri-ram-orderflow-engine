# Hermes Phase 3-2 — read-only calculator and Hermes tool route

> **Stage 5 note (2027-01-02):** the old OO/NOOA runtime was retired
> (`ooagent` service, `nooa_harness/`, `./nooa`/`nooa-market` mount,
> `nooa`/`nooa-cli` dependencies, NOOA credential fallback). The checklist
> rows below that name the retained `ooagent` path record the pre-Stage-5
> state.

**Phase 3-3 status (2026-12-23):** the disposable four-overlay staging proof
completed all packages 33-0 through 33-9: pinned images, migration/grants,
topology and reader ACLs, real pinned CLI and authorized Telegram handler
calls, switch/rollback checks, wall routes, shell check and Linux sandbox.
See the [Phase 3-3 runbook and evidence](HERMES_STAGE3_3_STAGING.md) and
`docs/artifacts/hermes-stage33-20261223164227/`. Phase 3-4 remains open; its
work packages are in the
[Phase 3-4 release runbook](HERMES_STAGE3_4_RELEASE.md). This is staging
evidence, not production release authority.

This is the stage 3-2 implementation of the migration's
[typed calculation surface](HERMES_MIGRATION_PLAN.md#stage-3--prove-the-new-tool-path).
It adds the isolated service code and client wiring; it does not deploy,
enable production traffic, remove OOAgent, or add any operation outside the
approved pilot.

## What is wired

- **Typed scenario (`market_scenario`)**: one `POST /v1/market/calculate`
  operation, `ofi_exceedance` for `SOLUSDT`/`futures`, `15m` horizon, `10s`
  buckets, and `20m` fit/distribution windows. The client sends the
  normalized typed request; the service returns the full versioned envelope
  (`request`, `snapshot`, `coverage`, `sources`, `status`, `reason`, `result`).
  Both typed clients use their generated tool spec to validate the wire
  version, exact request echo, and the operation's success fields and types.
  [Market doctrine](../hermes/profile/skills/market-doctrine/SKILL.md) owns
  the model's selection between published reads and direct calculations.
- **Opt-in tape diagnostics (`market_diagnostics`)**: four read-only
  operations — `ofi_intervals`, `average_depth`, `observations` and
  `price_impact_fit` — are wired through the same service route, schema
  owner and Hermes handler behind independent disabled-by-default switches
  (`SCENARIO_DIAGNOSTICS_ENABLED`, `MARKET_DIAGNOSTICS_ENABLED`). They cover
  the same proven 20m window and are not part of the approved Stage 3.4 OFI
  pilot/measurements.
- **Read-only live input adapter**: `market_service/runtime/scenario_inputs.py`
  reads the scenario Redis exact keys and the four `scenario_read` Postgres
  views through the reader-only identities. It verifies the reader session,
  checks fresh capture status/quality, proves the requested window with
  `capture-continuity-v2`, merges durable-first with the Redis events, and
  refuses stale, missing, gapped, capped, or non-proven evidence. It never
  has a writer fallback and never treats unavailable data as zero.
- **Shared trusted calculations**: the existing calculation registry remains
  the authority for the typed operation. The trusted wall calculation used
  by `wall_analysis` is also hosted by this service. `wall_analysis` uses
  `MARKET_SCENARIO_URL` `/v1/market/wall` when configured, and retains the
  existing `/wall` computation route when the URL is absent for rollback.
- **Arbitrary Python `compute`**: remains in the isolated
  `hermes-compute` sandbox with its existing same-turn read receipt. It is
  not moved into the store-connected service; the typed scenario result
  must never fall back to `compute`.
- **Existing `market_read`/probe**: unchanged. Its namespace surface,
  reader credentials and HTTP routes are not widened. The scenario input
  adapter uses the same reader-role/declared-key discipline, and tests hold
  both surfaces against the same fixtures.
- **Coverage boundary**: live attestations anchor to the last proven quote
  (`proven_through_ms`), which may precede the fixed database read clock;
  admission requires the proof span to cover the anchor and the operation's
  lookback, and reports both `live_read_at_ms` and `proven_through_ms`.
  A capture status timestamp slightly ahead of the Postgres read cutoff is
  tolerated within `capture-continuity-v2` clock-skew bounds (5s); far-future
  statuses still refuse `capture_status_invalid`.
- **Server request deadline**: `POST /v1/market/calculate` enforces a
  per-request `SCENARIO_REQUEST_DEADLINE_S` deadline (default `5.0s`),
  cancels in-flight acquisition, logs the sanitized cancellation and returns
  a typed `deadline_exceeded` error without a partial result. This is a time
  budget, not a queue/concurrency cap; the Hermes client keeps its outer
  `MARKET_SCENARIO_TIMEOUT_S` bound.

The service has no published port, no writer credentials, no default-network
membership, no shared writable volume, and no model or exchange access. It
joins `toolplane` (HTTP only there) and the internal `store-reader` network;
Hermes receives only the HTTP URL.

## Limits and future growth

The Phase 3-2 change does not introduce a new global request gate, queue
gate, or one-size-fits-all tool cap. It keeps the existing contracts:

- the typed calculation request/response encoding ceilings already owned by
  `market_service/market_calculation` (`8 KiB` / `16 KiB`);
- the existing operation input bounds (`MAX_ROWS`, bounded windows) and the
  Postgres reader role's statement/lock/connection settings;
- existing Hermes tool output limits.

Wall limits remain the existing wall-tool defaults and are configurable
without changing code or adding a new admission layer:
`SCENARIO_WALL_MAX_REQUEST_BYTES`, `SCENARIO_WALL_MAX_RESPONSE_BYTES`,
`HERMES_WALL_REQUEST_BYTES`, `HERMES_WALL_RESPONSE_BYTES`. Larger future
tools should add operation-specific bounds rather than a common new cap.

## Enablement

The service and model registration are separate switches and both default
off:

| Setting | Default | Meaning |
|---|---|---|
| `SCENARIO_SERVICE_ENABLED` | `false` | Refuses service startup until explicitly enabled. |
| `SCENARIO_DIAGNOSTICS_ENABLED` | `false` | Enables the four bounded tape diagnostics on the service and `/health`. |
| `MARKET_SCENARIO_ENABLED` | `false` | Registers `market_scenario` with Hermes CLI/Telegram when enabled. `market_read` works with either value. |
| `MARKET_DIAGNOSTICS_ENABLED` | `false` | Independently registers `market_diagnostics` with Hermes CLI/Telegram. |
| `SCENARIO_REQUEST_DEADLINE_S` | `5.0` | Per-request server acquisition/evaluation deadline in seconds. |
| `MARKET_SCENARIO_URL` | empty | Hermes-only service base URL (`http://market-scenarios:8070` in the Compose overlay). |

The deployment sequence is:

1. Complete Phase 3-1 store auth and scoped grants
   ([runbook](HERMES_STAGE3_1_STORE_ACCESS.md)).
2. Merge the four Compose files for a staging project:

   ```sh
   docker compose --env-file <staging-env> \
     -f docker-compose.yml \
     -f docker-compose.scenario-grants.yml \
     -f docker-compose.store-reader.yml \
     -f docker-compose.scenario-service.yml \
     --profile scenario-grants config
   ```

   Run the grant job once after the database migration, then build the
   candidate image and start `market-scenarios` only after auth and grants
   have passed. Set `SCENARIO_SERVICE_ENABLED=true` in the staging env to
   start the service; set `MARKET_SCENARIO_ENABLED=true` only when testing
   the model catalog.
3. In staging, call `/v1/market/calculate` directly first, then test actual
   pinned Hermes CLI and authorized Telegram tool calls. The service binds
   its toolplane alias and publishes no port.

Rollback is flag-first: set `MARKET_SCENARIO_ENABLED=false` to remove the
model tool without stopping the read tool, then unset the service overlay or
`SCENARIO_SERVICE_ENABLED=false`. Removing `MARKET_SCENARIO_URL` restores
the existing wall-analysis path. Keep store authentication and scoped
grants in place; never restore anonymous Redis. Do not reset volumes or
delete evidence.

## Qualification

Unit/schema/shape checks run offline in the repo image:

```sh
python -B -m unittest -q \
  tests.test_stage2b_ofi_exceedance tests.test_stage3_store_access \
  tests.test_stage3_live_scenario tests.test_hermes_compute \
  tests.test_hermes_scenario tests.test_hermes_profile
python -B -m market_service.market_calculation.hermes_schema --check
```

For model routing qualification, run fresh turns in the pinned staging CLI
and authorized staging Telegram with the cases in the market doctrine's
tool-selection table. Also ask for an ambiguous beta, unsupported touch odds,
and a bounded diagnostic with capped detail. Exercise an unregistered tool
and an enabled tool whose service returns a refusal. Record the actual tool
and operation, request echo, call count, final status, and elapsed time for
the baseline and candidate. A clear typed request should make one calculation
call. Ambiguous requests should clarify before calling. A refusal should end
the calculation and preserve its reason. Admitted scope follows the service
and registration flags in staging.

Real-store isolated checks:

```sh
python3 -B tests/scenario_redis_fixture.py
SCENARIO_LIVE_TEST_DOCKER_HOST=unix://$HOME/.docker/run/docker.sock \
  bash tests/scenario_live_fixture.sh
```

The PG fixture uses a Unix-socket-only, no-network Postgres 16 cluster,
provisions `scenario_ro` with the Stage 3-1 prerequisites, seeds a complete
continuity-bearing tape, and verifies the live adapter through the actual
four scoped views. The Redis fixture verifies authentication, scoped keys,
off-pair denial and same-volume rollback. Neither uses production `.env`,
production volumes or exchange/model network calls.

## Still open before live release

- Fresh pinned image builds and staging deployment in the approved release
  window; measure worker freshness, probe p95 and store load under the real
  cadence.
- Site-specific Postgres HBA/ACL changes and the staging network subnet.
- Real pinned Hermes CLI/Telegram model-call proof with the service and
  model flags on/off, including the existing profile-volume rollback test.
- Other scenarios/horizons, Route B fit history and any further
  `market_diagnostics` operations remain disabled; the four diagnostics above
  are implemented but are not part of the approved OFI pilot scope.
  `compute` remains an isolated arithmetic sandbox, not a calculation backend.
- Production cutover and OOAgent retirement belong to stages 4–5 and need
  separate approval.

## Next agent handoff checklist

The Phase 3-2 implementation is committed on `main` together with the Phase
3-1 store-access commits. The next agent should start from that clean tree
and preserve all evidence and concurrent Stage 2 records.

1. **Read first:** `docs/HERMES_STAGE3_2_CALCULATOR.md` (this file),
   `docs/HERMES_STAGE3_1_STORE_ACCESS.md`, `docs/HERMES_MIGRATION_PLAN.md`,
   `docs/HERMES_MIGRATION_CONTRACT.md`, and the profile doctrine under
   `hermes/profile/` (`HERMES.md`, `SOUL.md`,
   `skills/market-doctrine/SKILL.md`).
2. **Inspect the implementation:** `market_service/runtime/scenario_inputs.py`
   (reader-only adapter and continuity gate),
   `market_service/commands/scenario_server.py` (HTTP routes),
   `market_service/market_calculation/{registry,operation,wall,hermes_schema}.py`,
   `hermes/plugins/market/__init__.py` (`market_scenario`),
   `hermes/plugins/compute/__init__.py` (wall route selection) and
   `docker-compose.scenario-service.yml`.
3. **Re-run isolated checks before changing anything:**
   ```sh
   python -B -m unittest -q \
     tests.test_stage2b_ofi_exceedance tests.test_stage3_store_access \
     tests.test_stage3_live_scenario tests.test_hermes_compute \
     tests.test_hermes_scenario tests.test_hermes_profile
   python -B -m market_service.market_calculation.hermes_schema --check
   python3 -B tests/scenario_redis_fixture.py
   SCENARIO_LIVE_TEST_DOCKER_HOST=unix://$HOME/.docker/run/docker.sock \
     bash tests/scenario_live_fixture.sh
   ```
4. **Staging qualification still to perform:** build fresh pinned images
   (including the Hermes base by digest, not the moving `:latest` default),
   create the explicit staging env with synthetic secrets and the ordered
   overlays, verify the Redis/Postgres reader ACLs and site-specific HBA,
   then exercise `market_scenario` from real pinned CLI and authorized
   Telegram calls with `SCENARIO_SERVICE_ENABLED` and
   `MARKET_SCENARIO_ENABLED` independently on/off. Include the existing
   Hermes profile-volume rollback check and the Linux sandbox tests.
5. **Release gates:** measure worker freshness, probe p95, store load and
   wall-route limits under real cadence; confirm the route cannot publish,
   join worker groups, read closed data or expose credentials; then proceed
   to Stage 4 staging/cutover rehearsal only after operator approval.
6. **Do not do by implication:** enable production, deploy to the live
   stack, retire OOAgent, broaden the OFI scope/horizon, add other scenario
   operations or `market_diagnostics`, add a blanket queue/concurrency cap,
   or move arbitrary Python `compute` into the store-connected service.
   Report exact commands, image IDs, fixture evidence and open failures.

## Remaining Stage 3 work — explicit status

The following is the complete remaining Stage 3 release checklist. Checked
items are implemented in source and covered by isolated fixtures, **not**
production deployment.

### Phase 3-1 store access (remaining deployment gates)

- [x] Authenticated Redis identities and ACL generation; scenario Redis
  reader; scoped Postgres views; opt-in `store-reader` topology; isolated
  Redis/PG qualification.
- [x] Build/qualify fresh pinned images for Redis and all four writers
  (`poller`, `calculation`, `analysis`, operator paths).
  (Disposable Phase 3-3 staging images; production target rollout remains
  open below.)
- [ ] Inventory and migrate all external/host/cron/systemd/CI Redis callers.
  (The legacy OOAgent one-shot binding was retired at Stage 5, 2027-01-02.)
- [ ] Recreate the staging stack with real file-backed secrets, verify
  file ownership/mode, rotation/recreate behavior, restart/AOF recovery and
  same-volume rollback while keeping anonymous access disabled.
- [ ] On the target Postgres database, preserve required existing grants and
  revoke `PUBLIC` TEMP and the five large-object/WAL function grants; verify
  effective reader privileges and existing probe/legacy clients still work.
- [ ] Apply site-specific ordered `pg_hba.conf` SCRAM rules for
  `scenario_ro` (target DB, approved reader subnet, reject elsewhere) and
  verify actual subnet/reachability.

### Phase 3-2 calculator/tool release (remaining gates)

- [x] Source implementation and isolated qualification for the live OFI
  reader, `market-scenarios` service, `market_scenario` client, wall route,
  doctrine, generated schema and public tests/fixtures.
- [x] Build fresh pinned candidate images (including pinned Hermes base by
  digest, not moving `:latest`) and run the actual four-overlay Compose
  staging project with synthetic secrets and disposable volumes.
- [x] Verify `scenario-db-init`, service startup/health, toolplane-only HTTP
  binding, no published port, no default-network membership, no writer
  credentials, and authenticated Redis/Postgres access inside the running
  service.
- [x] Prove the real pinned Hermes CLI and authorized Telegram calls:
  generated schema, actual handler invocation, request echo, complete typed
  payload, expiry/historical labeling, refusal/insufficient behavior, no
  `compute` fallback, and independent service/model switches on and off.
- [x] Verify flag-off rollback with both an existing Hermes profile volume
  and a fresh volume; confirm `market_scenario` disappears from both catalogs
  while `market_read` remains available; exercise wall route and legacy
  rollback path.
- [x] Run the current `hermes_shell_check`/Linux sandbox checks in the built
  Hermes image and complete the Hermes-owned credential/fallback item from
  the Stage 3 plan.
- [ ] Close the release matrix: per-operation owner/surface/version/scope/
  horizon, success and qualified-null fixtures, measured request/latency
  budgets, operation-specific row/time/resource bounds, deadline
  cancellation, and load impact on worker freshness, probe p95 and stores.
  No new blanket queue/concurrency cap is required by this implementation;
  document any per-tool limit chosen from measurements (wall limits are
  configurable).
- [ ] Exercise live staging failure/refusal cases for stale status, stale
  anchor, open gap, non-exact quality, missing source, capped tape, wrong
  pair/horizon/window, malformed/oversized requests, service outage and
  tampered response; verify the probe/`market_read` surface is unchanged.
- [ ] Record the approval/release image IDs and rollback evidence; only then
  proceed to Stage 4 staging/cutover with OOAgent disabled and Stage 5
  retirement after acceptance. Production deployment is not authorized by
  this handoff.

## Phase 3-3 and Phase 3-4 handoff

The plan previously grouped the remaining Stage 3 work under its items 2–3.
For an unambiguous handoff, the remaining phases are defined as follows.
Phase 3-3 is **complete on disposable staging** (2026-12-23); Phase 3-4
**remains open** for release-matrix, load/failure proof and sign-off.

**Contract mapping note:** the authoritative
[migration contract](HERMES_MIGRATION_CONTRACT.md#9-delivery-sequence-gates-and-rollback)
defines Stages 0–5, not Phase 3-3/3-4. Phase 3-3/3-4 below are handoff
subdivisions of Stage 3 release gates. The contract's Stage 3 owns adding
Hermes tools incrementally and finishing the registry dispositions in
§7 (not only the OFI pilot); Stage 4 owns cutover with OOAgent disabled;
Stage 5 owns actually deleting `ooagent`, its command mount/package,
dependencies and credential fallback. Do not treat Phase 3-3/3-4 as
authority to skip the remaining Stage 3 tool implementations or to move
cutover/removal earlier.

### Phase 3-3 — Pinned staging deployment and real Hermes tool proof

The [Phase 3-3 staging runbook](HERMES_STAGE3_3_STAGING.md) documents the
implemented disposable-staging preflight and the completed staging proof.
Sanitized evidence is in `docs/artifacts/hermes-stage33-20261223164227/`.

- [x] Build fresh pinned candidate images for Redis, `poller`, `calculation`,
  `analysis`, operator paths, `market-scenarios` and
  Hermes; pin the Hermes base by digest, not moving `:latest`, and record
  provenance.
- [x] Start a disposable four-overlay staging project with synthetic
  file-backed secrets, disposable volumes and no production `.env`; run
  migration/grant prerequisites and `scenario-db-init` in order.
- [x] Verify running-service health, toolplane-only listener, no published
  port, no default-network/store-reader leakage, authenticated Redis/Postgres
  reader access and absence of writer credentials in service/Hermes.
- [x] Prove real pinned Hermes CLI and authorized Telegram tool calls:
  `market_scenario` schema generation, actual handler calls, typed payload,
  request identity, expiry/historical labeling, refusal/insufficient cases,
  no `compute` fallback, independent service/model flags and
  existing-profile-volume rollback; verify `market_read` remains unchanged.
- [x] Exercise `wall_analysis` through `/v1/market/wall` and verify removal
  of `MARKET_SCENARIO_URL` restores the existing `/wall` path; recheck the
  wall-report contract.
- [x] Run `hermes_shell_check`, Linux sandbox tests and complete the
  Hermes-owned credential/temporary-fallback item from the Stage 3 plan.

### Phase 3-4 — Release matrix, load proof and Stage 3 sign-off

The executable package plan, evidence requirements and sign-off gates are in
the [Phase 3-4 release runbook](HERMES_STAGE3_4_RELEASE.md).

- [ ] Complete the release matrix for the single approved
  `ofi_exceedance` pilot (`SOLUSDT/futures`, `15m/10s`, `20m` fit and
  distribution): owner, surface, method/policy versions, success and
  qualified-null/refusal fixtures; document all other operations/horizons
  as disabled/not qualified.
- [ ] Measure response latency, CPU/memory, store load, probe p95, worker
  freshness/group health and wall-route limits under representative
  cadence; select and document any per-tool/configurable bounds from
  measurements, without a new blanket queue/concurrency gate. Verify
  deadline cancellation and overload behavior.
- [ ] Run the failure/refusal matrix on staging: stale status/anchor, open
  gap, non-exact quality, missing/capped source, wrong pair/horizon/window,
  malformed/oversized request, tampered response, service timeout/outage,
  and existing read-tool regression. Confirm stable typed reasons, no
  writes/group mutation, no closed-data access and no secret leakage.
- [ ] Record approval image IDs, metric observations, rollback artifacts,
  same-volume rollback evidence, secret rotation/recreate behavior and an
  auth-compatible retained OOAgent/operator binding; obtain operator and
  market-method-owner sign-off.
- [ ] Freeze the Stage 3 sign-off record and hand off the Stage 4
  staging/cutover rehearsal plan. Do not enable production, retire OOAgent,
  add other scenario operations or `market_diagnostics`, or move Python
  `compute` into the calculation service during these phases.
