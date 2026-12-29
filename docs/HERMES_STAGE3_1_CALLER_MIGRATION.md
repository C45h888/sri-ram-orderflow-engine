# Hermes Phase 3-1 — external Redis caller inventory and authenticated migration

This is the caller-side work package of the
[Phase 3-1 store-access runbook](HERMES_STAGE3_1_STORE_ACCESS.md) ("Inventory
**external** Redis callers: host CLI, scheduled jobs, CI, maintenance, and the
retained OOAgent operator path"). It records what was found in the repository,
the authenticated migration path for each caller, and the confirmations that
remain with the operator. It does not build images or run the staging
deployment; those belong to the
[Phase 3-3 staging runbook](HERMES_STAGE3_3_STAGING.md).

Inventory date: 2026-12-23. Working tree at the time of the scan: `main` with
the Phase 3-3 repository integration in progress.

## In-repo caller inventory

| # | Caller | Surface | Store access today | Post-auth identity | Migration |
|---|---|---|---|---|---|
| 1 | `.monitor/orderflow_monitor.py` | Host process, long-running | `aioredis.from_url(REDIS_URL)` with bare default `redis://127.0.0.1:6379/0`; `GET latest:{symbol}:raw` + blocking `XREAD stream:raw:{symbol}` from `$` (no consumer group) | `interpret` (probe namespace reader): both keys are the declared probe namespaces `raw.latest` / `raw.stream` | **Code patch** (this package): route the connection through the same credential-file contract as the runtime (`PROBE_REDIS_URL` + `REDIS_READER_PASSWORD_FILE`); see below |
| 2 | `nooa market` host CLI (`./nooa`, console script `nooa-market` → `market_service/commands/nooa_cli_ext.py`) | Host process, interactive | `RedisRuntimeStore(settings.redis_url, …)` for read paths (`market read/envelope`) and the `store` group (namespace listing, `store purge --yes` retired-key upkeep). Poller/worker control goes over the control HTTP ports, not Redis | `market_writer` for store reads/purge (the writer class owns the runtime prefix; `store purge` is existing operator maintenance) | **Config-only**: `REDIS_URL=redis://market_writer@127.0.0.1:6379/0` + private `REDIS_WRITER_PASSWORD_FILE`. `runtime/redis_credentials.py` already resolves the file for host clients; no code change |
| 3 | `market_service/commands/probe_cli.py`, `capture_coverage.py` | Host process, interactive/diagnostic | `PROBE_REDIS_URL` + `REDIS_READER_PASSWORD_FILE` contract already implemented (probe dispatch, coverage diagnostics) | `interpret` | **Config-only** (set the two variables against the deployment host); retain the existing `interpret_ro` Postgres reader configuration |
| 4 | Retained `ooagent` one-shot (`docker compose run --rm ooagent …`) | Compose | Compose secret `redis_writer_password` + `REDIS_URL=redis://market_writer@redis:6379/0` already wired in `docker-compose.yml` | `market_writer` | **Qualification only** (belongs to Phase 3-3 package 33-1: fresh image + one-shot authenticated run). Host operators running the equivalent `nooa-market` path follow row 2 |
| 5 | `scripts/deploy-vps.sh` | Host script | No direct Redis client: in-container `redis_access.py healthcheck` (Unix-socket credentials) + compose build/up; **refuses** to deploy unless the authenticated health check passes | n/a (workers only) | None; it already gates on the new store auth |
| 6 | `scripts/capture_bookticker.py` | Host script | Binance WS only, no Redis | n/a | None |
| 7 | Service processes (`poller`, `calculation`, `analysis`, health/hygiene/prune in the Redis image) | Compose | File-backed secrets already wired in compose | writer / interpret / socket-only maintenance roles | Image builds + recreation are Phase 3-3 (33-1/33-2) |

CI: **none found** — the repository has no `.github/`, `.gitlab-ci*`, or other
pipeline definitions that touch Redis.
Cron/systemd/launchd: **none defined in the repository.** Any scheduled jobs
live outside it (see operator checklist).

## Current host configuration gap (this workstation)

The live local `.env` (uncommitted) still carries the pre-auth surface:

- `REDIS_URL=redis://127.0.0.1:6379/0` — a bare URL. The Phase 3-1 base change
  rejects unauthenticated connections intentionally, so every host caller must
  move before the Redis cut, or lose access.
- Legacy `REDIS_READER_PASSWORD` (the old prefix-wide reader secret) — remove
  it once the authenticated rollout is accepted; it must never resurrect a
  prefix-wide credential.
- No `RUNTIME_SECRET_DIR`, no role-qualified URLs, no `*_PASSWORD_FILE` keys —
  the host caller migration has not started here.

Target host configuration (matches `.env.example` and the runbook):

```text
RUNTIME_SECRET_DIR=./.secrets          # host-private directory, excluded from source and build context
REDIS_URL=redis://market_writer@127.0.0.1:6379/0
REDIS_WRITER_PASSWORD_FILE=./.secrets/redis-writer-password
PROBE_REDIS_URL=redis://interpret@127.0.0.1:6379/0
REDIS_READER_PASSWORD_FILE=./.secrets/redis-probe-password
```

Secrets live only as files under `RUNTIME_SECRET_DIR` (five distinct URL-safe
values ≥32 chars, `0700` dir / `0444` files readable by the granted service
users), never in `.env`. Record version identifiers, not values.

## The `.monitor/orderflow_monitor.py` patch

The monitor is the one in-repo host client that cannot consume the new
contract today: it builds its connection straight from a bare URL. The patch
ships with this package:

- `PROBE_REDIS_URL` (preferred) or `REDIS_URL` selects the endpoint, matching
  the direct-probe convention (`PROBE_REDIS_URL=redis://interpret@127.0.0.1:6379/0`).
- `REDIS_READER_PASSWORD_FILE` supplies the `interpret` credential; the file
  content is validated (≥32 URL-safe chars, at most one terminal newline) and
  never logged.
- If a credential file is set but the URL has no username, the monitor selects
  the `interpret` role explicitly (the reader file is the probe credential by
  definition; a wrong-role file fails at AUTH time, visibly).
- Without a credential file the monitor still connects anonymously — it keeps
  working against the current unauthenticated store and then shows explicit
  `NOAUTH`/denial errors after the cut instead of failing silently. It must be
  migrated before the production Redis authentication rollout.

Run the monitor post-migration with:

```sh
PROBE_REDIS_URL=redis://interpret@127.0.0.1:6379/0 \
REDIS_READER_PASSWORD_FILE=./.secrets/redis-probe-password \
  python3 .monitor/orderflow_monitor.py
```

## Operator checklist (blocks the production cut, not this document)

1. **VPS-side scheduled jobs**: confirm with the operator owner whether any
   cron/systemd/launchd/CI job on the deployment host opens a Redis connection
   (backups, monitors, archive automation). The repository cannot prove a
   negative here. Stale README examples are not evidence of usage.
2. **Archive/answer automation**: confirm whether any external consumer reads
   exact historical answers or fit archives through Redis directly; those reads
   must be mapped to an authenticated identity or retired with the Stage 2
   command disposition.
3. **Hold condition** (from the runbook): if a real caller cannot consume
   authenticated configuration (no password-file support and no compatible
   image), hold the rollout approval and qualify a private explicit
   authenticated binding for it first. Do not rely on reverting Redis to an
   anonymous server.
4. **Migration order at the cut** (coordinated restart, operator-owned):
   stop affected host callers and external jobs → recreate `redis` with
   authentication → recreate the four writers with their existing profiles →
   restart the migrated host callers with role-qualified URLs + credential
   files → re-enable external jobs. Keep any host Redis mapping on loopback.
5. **Rotation**: file-backed credentials rotate as one coordinated change for
   the server and all clients; recreate containers after replacing a
   bind-mounted secret file so every client sees the new inode.

## Rotation/recreate rehearsal (completed alongside this package)

`tests/scenario_rotation_fixture.py` rehearses the runbook rotation contract
on disposable stores with synthetic secrets: coordinated rename-rotation of
all seven secrets, Redis recreation on the same volume, AOF/worker-group
survival, new-credential authentication for writer/probe/`scenario_reader`,
explicit rejection of the previous credential, and intact denials. It passed
on both the source-overlay image and the qualified candidate
`crypto-ai-anal-redis:stage3-20261223-1621z-r2`. Engine note recorded there:
on Docker Desktop/virtiofs an un-recreated client transparently re-resolves
the renamed bind path, so the "recreate so clients see the new inode" rule is
an inode-semantics (Linux engine) requirement — recreation stays mandatory
and is exercised by the fixture. Evidence:
`docs/artifacts/stage3-peer/rotation_fixture_*.log`.

## Status

- [x] In-repo caller inventory (this document)
- [x] `.monitor/orderflow_monitor.py` authenticated-binding patch
- [x] Rotation/recreate + AOF/same-volume rehearsal (fixture level, incl. the
  qualified candidate image)
- [ ] Operator confirmation of VPS-side external jobs (cron/systemd/CI)
- [ ] Host `.env`/`.secrets` transition executed at the coordinated cut
- [ ] Post-cut verification: monitor reads via `interpret`, CLI reads/purge via
  `market_writer`, probe tools unchanged
