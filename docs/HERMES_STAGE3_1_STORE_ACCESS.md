# Hermes Phase 3-1 — store access, staging, and rollout

This is the Phase 3-1 authentication and topology work package of the
[migration plan](HERMES_MIGRATION_PLAN.md#stage-3--prove-the-new-tool-path).
Phase 3-1 does not add the calculator service, scenario HTTP route, Hermes tool,
or live admission. The [Stage 2 runbook](HERMES_MIGRATION_STAGE2.md) still
owns capture/proof and operator acceptance. A source change or isolated
test does not mean a deployed stack has switched to these credentials.

> **Stage 5 note (2027-01-02):** the retained `ooagent` service and the
> `NOOA_API_KEY` fallback referenced below were retired at Stage 5. The
> writer key is now consumed by `redis` + `poller/calculation/analysis` only.

**Next workflow:** Phase 3-2 now implements the read-only input adapter,
`market-scenarios`/`/v1/market/calculate`, `market_scenario` and the wall
calculation route in source; see
[HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md). Stage the
overlays in order (`scenario-grants`, `store-reader`, `scenario-service`)
using synthetic/disposable credentials first. The remaining Stage 3 work is
defined as Phase 3-3 (pinned staging and real Hermes tool proof) and Phase
3-4 (release matrix, load proof and sign-off) in that runbook and the
[migration plan](HERMES_MIGRATION_PLAN.md).
Phase 3-3 completed on disposable staging on 2026-12-23; see the
[Phase 3-3 runbook and evidence](HERMES_STAGE3_3_STAGING.md). Phase 3-4
remains open in the [Phase 3-4 release runbook](HERMES_STAGE3_4_RELEASE.md).
Production activation and Stage 4/5 cutover are still separate operator
approvals.

## Runtime contract

| Identity | Boundary |
|---|---|
| Redis `market_writer` | Named application writer for poller, calculation, analysis, retained OOAgent and authorized host operators. Writes are limited to the runtime prefix and the commands needed for publishing, governed worker groups, and existing operator maintenance. It cannot change ACLs/configuration or flush stores. This is one compatible writer class, not a distinct identity for each worker. |
| Redis `interpret` | Probe reads only, including the existing operator `capture_coverage` Redis diagnostics. Its allowlist is generated from the declared probe namespaces, with separate `GET` and stream-read permissions; no published writes or consumer-group commands. It cannot read closed prefixes, other deployments, or arbitrary keys. |
| Redis `redis_health`, `redis_hygiene`, `redis_prune` | Separate local credentials over the Redis Unix socket. Health checks authenticated `PONG` plus a new unauthenticated connection denied. Hygiene observes persistence/key count; pruning scans and trims its existing stream families. Neither maintenance credential is available to Hermes or the probe. |
| Redis `scenario_reader` | Absent by default. The grants overlay allows only the configured WebSocket pair's `micro.status` and bounded acquisition of `micro.events` and `micro.status.events`. Redis enforces command/key scope; row and time limits are part of the 3-2 acquisition code, not ACLs. |
| Postgres `interpret_ro` | Existing probe role and grants, unchanged. The probe continues to require explicit reader bindings, independently of its host calculation process's writer configuration. |
| Postgres `scenario_ro` | Dedicated login provisioned after the Stage 2C schema; SELECT only on four pair-filtered `scenario_read` views for quote tape, segment, frame, and transition evidence. No base-table rights, fit ledger, or Route B for this pilot. Future operations must specify and review their own extra inputs. |

The Redis default user is disabled from first listen; there is no open
bootstrap or fallback. The ACL is generated at boot in a private tmpfs from
the mounted secrets, not stored alongside AOF/RDB or passed on a command
line. Redis 7.4's internal AOF replay uses the default user's command rules
to recheck persisted transactions. Those internal permissions are retained
while the default user is off and has no password or `nopass` flag, so no
client connection can use it. Do not remove those rules based on a PING-only
test; verify actual transaction and worker-group replay.
The app Redis URL identifies the role/endpoint; its password stays
out of the URL. `market_read` remains on the existing probe. Hermes and its
compute container hold no store credential. Auth over these local networks
is not TLS; this change does not authorize exposing the store ports remotely.

Network layers:

- Base Compose preserves `default` for the stores and existing workers. The
  `calculation-control` and `calculation-probe` bindings stay distinct.
- `docker-compose.scenario-grants.yml` provisions credentials only; it adds
  no network or ingress, and its Postgres job is explicitly targeted.
- `docker-compose.store-reader.yml` additionally puts **only Redis and
  Postgres** on an isolated internal bridge. Existing consumers still use
  `default`; the new `redis-scenario-store` and `postgres-scenario-store`
  aliases resolve from the reader edge. Nothing in 3-1 attaches Hermes or
  runs a scenario service. In 3-2 that service is the only app on the reader
  network and its HTTP address must bind only on `toolplane`.

## Prepare the change

1. Assign an operator owner and approve a brief, coordinated Redis/client
   restart. Inventory **external** Redis callers: host CLI, scheduled jobs,
   CI, maintenance, and the retained OOAgent operator path. The base change
   rejects old bare URLs intentionally. Hold approval if a real caller
   cannot use authenticated configuration.
2. Use a deployment-managed directory (`RUNTIME_SECRET_DIR`, default
   `.secrets/`, excluded from source and build context). Provide five
   **distinct** URL-safe random secrets at least 32 characters long, with
   at most one terminal newline. For example, 32 random bytes encoded as hex
   produce a 64-character secret. Keep the host directory private and make
   the mounted files readable by the non-root service users granted each
   file. With Compose's file-backed secrets, host file ownership and mode
   matter; verify they work on the deployment engine. Do not populate a
   shared `.env` with the secret values. Remove any obsolete
   `REDIS_READER_PASSWORD` value once the authenticated rollout is accepted.

   ```text
   redis-writer-password     redis + poller/calculation/analysis
   redis-probe-password      redis + calculation probe
   redis-health-password     redis only
   redis-hygiene-password    redis only
   redis-prune-password      redis only
   redis-scenario-password   opt-in; redis (future scenario service: reader only)
   postgres-scenario-password opt-in; owner bootstrap (future scenario service: reader only)
   ```

   Authorized host writer clients use `REDIS_URL=redis://market_writer@127.0.0.1:6379/0`
   and a privately readable `REDIS_WRITER_PASSWORD_FILE`. Direct probe and
   capture-coverage clients explicitly select `interpret` with
   `PROBE_REDIS_URL` and `REDIS_READER_PASSWORD_FILE`; retain the existing
   Postgres probe reader configuration. Do not distribute writer files to
   read-only operators. Record version identifiers, not credential values.
3. Pin candidate images and a rollback set. The rollback set must work with
   authenticated Redis on the **same** store volumes. If a pre-change client
   cannot consume a mounted password file, qualify an auth-compatible image
   or a private explicit authenticated legacy binding before rollout; do
   not rely on reverting Redis to an anonymous server.

## Rollout gates

Run these first in a separate Compose project using synthetic secrets,
private fixture networks, sanitized/disposable volumes, no published ports,
and no live model or exchange. Ensure the staging configuration does not
load production `.env` via an `env_file` entry. The normal VPS worker refresh
is **not** the store-auth rollout; it refuses Redis without the authenticated
health check and does not recreate store dependencies.

1. **Base auth, existing topology.** Keep both overlays off. Recreate Redis
   and every affected client with the planned bindings. A newly connected
   unauthenticated or incorrectly authenticated writer must be denied. An
   authenticated writer must publish and advance raw, derivatives and worker
   outputs; real worker groups must create/read/resume and the poller's
   maxmemory check must still report its measurement. Verify CLI/operator
   reads and controls, fit projection and retained archive access as
   applicable; test the UNIX-socket clean/prune jobs and the probe's read
   tool. Restart Redis on the same staging volume, recheck denied and allowed
   cases, and prove the existing evidence and groups survived. Record the
   agreed freshness, lag and probe-latency baselines over representative
   cadences, not just a green health check.
2. **Add scoped grants without the reader network.** Use the grants overlay
   to provision the scenario role in Redis on restart. After `db-init`
   applied Stage 2C and the regular reader grants, use the owner-only
   `scenario-db-init` job. PostgreSQL owners must explicitly inspect effective
   `PUBLIC` and inherited rights: the scenario login must not inherit
   database `TEMPORARY`, app-object access or schema creation. Preserve
   `TEMPORARY` for any identified existing consumers by granting it directly
   before removing the `PUBLIC` grant; do not change shared grants silently.
   The same prerequisite applies to the PostgreSQL built-in functions listed
   in [the role SQL](../db/scenario_reader_role.sql) that can create persistent
   large objects or emit WAL messages. Apply changes only to the target DB;
   the provisioner checks effective privileges and does not alter shared ACLs.
   Before network attachment, configure ordered `pg_hba.conf` rules: an
   explicit SCRAM allow for `scenario_ro` on the target database and approved
   reader subnet, then rejected connections for that role elsewhere, ahead
   of existing broad rules. Validate and reload as owner without changing
   existing writer or probe authentication. Probe and existing processes
   must still run and be verified after any database access change. On real
   seeded stores, prove allowed reads and explicit denials for writes,
   producer/group commands, closed evidence,
   base tables, and off-pair inputs. A missing fixture is not a permission
   denial. Failed bootstrap or mismatch of configured WS pair blocks the gate.
3. **Add the isolated bridge.** Apply the reader-network overlay only after
   the first two gates. Verify Docker's actual membership and reachability:
   reader-network peers reach the named store endpoints but cannot use them
   unauthenticated; default clients keep working; toolplane clients cannot
   reach the stores or `calculation-control`; unrelated network peers cannot
   reach the reader bridge. Recheck the roles against real stores from that
   topology. No Hermes registration, HTTP listener, or live scenario is
   enabled by either overlay.

The approval record should include the deployed image IDs, explicit pair and
venue, schema revision, observed privilege and connectivity checks, worker
freshness versus baseline, and the same-volume rollback result. Staging
evidence is not production approval. Any production restart, credential cut,
or topology change needs the operator's release window.

### Rehearsal commands

On the qualification host, with cached images and no production environment:

```sh
python3 -B tests/scenario_redis_fixture.py
bash tests/scenario_pg_fixture.sh
```

The Redis fixture creates a unique Compose project, exercises the overlays
in order with synthetic secrets, and tests removing them on the same AOF.
By default it overlays candidate source on the cached Redis image. To test
the actual candidate image, build it under a **separate** tag and use
`python3 -B tests/scenario_redis_fixture.py --redis-image <candidate-tag>`.
The PG fixture exercises the owner command after a real migration with
SCRAM. Its header documents local Docker socket and image overrides. These
fixtures do not start Binance, the live workers, or a model. Run the
existing Stage 1 cadence/freshness rehearsal separately against the pinned
authenticated writer builds before approving a deployment.

For a reviewed staging environment, use its explicit project, env file,
and staging-safe Compose overrides in place of bare `docker compose`:

1. Use only base Compose plus staging overrides. Build or pin the Redis
   and four client images. Stop the affected clients and external jobs;
   recreate `redis`, wait for the auth health check, and recreate `poller`,
   `calculation`, and `analysis` with their existing profiles. (The retained
   `ooagent` one-shot named by the original procedure was retired at
   Stage 5, 2027-01-02; there is no `ooagent` service to run.) Re-enable
   prepared external jobs. Keep any host Redis mapping on loopback.
2. Add `-f docker-compose.scenario-grants.yml` (before the staging override).
   Recreate `redis` with the optional file/scope. With the target DB's
   prerequisite ACL/HBA changes approved, run
   `run --rm scenario-db-init` (targeting it activates its profile). The
   job follows `db-init`; neither this command nor its overlay starts an
   HTTP service. Check pair scope and denial before proceeding.
3. Add `-f docker-compose.store-reader.yml` (also before the staging
   override) and recreate the two stores, preserving the named volumes.
   Use the actual reader network subnet in the ordered HBA allow; a site
   needing a stable subnet should pin it in its staging/deployment override.
   The preceding no-network grant checks may use an explicitly approved
   fixture subnet; remove any temporary allow before this gate. An example
   of the rule ordering, where the first line uses site-specific values:

   ```text
   host <target-db> scenario_ro <approved-reader-cidr> scram-sha-256
   host all         scenario_ro 0.0.0.0/0              reject
   host all         scenario_ro ::/0                   reject
   local all        scenario_ro                       reject
   ```

   Put these ahead of generic allow rules. Rehearse that `scenario_ro`
   cannot connect to the maintenance database or from the default network.

## Failures, rollback, and drift

- Rotate file-backed credentials as one coordinated change for the server
  and affected clients. Recreate containers after replacing a bind-mounted
  secret file so they all see its new inode. On failure, restore the previous
  authorized secret versions on both sides and recreate; keep the default
  user disabled. Recheck actual auth, not just container state.
- Stop or detach new consumers/reader-network membership before rolling back.
  Keep authentication enforced and use compatible images/credential
  bindings. Do not reset volumes, downgrade capture tables, recreate worker
  groups, or restore the anonymous Redis default. The named roles are source
  configuration, not Redis-volume state.
- Turning off the grant overlay and recreating Redis removes the scenario
  ACL user. Removing an overlay does **not** revoke the Postgres role. If
  decommissioning or revoking it, the database owner disables login and
  closes any existing scenario sessions after stopping the consumer; do not
  drop evidence. Reprovision before re-enabling with verified new scope.
- If the declared probe namespaces change, run
  `python -m market_service.commands.redis_acl_manifest` and commit the
  generated manifest. `--check` detects stale images at review time when
   run against the release source. A new reader operation never gets a
   prefix-wide credential as a shortcut.

## Source-level qualification

- Redis 7.4.12 (disposable Compose project): anonymous and default AUTH
  denied; authenticated app publishing, worker-group commands, probe read,
  scoped Redis reader access, and read-only/closed/off-pair denials verified.
  Raw Lua writes and group state survived container recreation on the same
  AOF. Removing both overlays removed the optional Redis login without
  losing the raw publication or group. The toolplane fixture could not
  connect to the Redis or Postgres reader IPs; a reader-edge fixture could
  reach both aliases. Redis source was overlaid on the cached image; this is
  not qualification of a newly built release image.
- PostgreSQL 16.16 (disposable cluster): migrated schema, owner bootstrap,
  exact-pair view reads, legacy probe grant compatibility, negative access
  checks and ACL drift, and SCRAM credential rotation passed. The fixture
  checks ACLs on a real database; site-specific HBA rules remain an operator
  gate before any deployment.
