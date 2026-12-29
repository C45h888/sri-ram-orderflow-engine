# Stage 3 peer-session findings — handoff to the Phase 3-3 workstream

Recorded 2026-12-23 by the parallel Stage 3 worker (goal: non-colliding
Phase 3-1 caller migration + Phase 3-4 release-matrix preparation). Nothing
here modifies Phase 3-3 surfaces; these are inputs for packages 33-1…33-8.

## 1. Redis candidate image defect — root-caused and fix verified

- Symptom: a redis image built from `docker-redis/` exits at startup with
  `python3: can't open file '/usr/local/bin/redis_access.py': [Errno 13]
  Permission denied` when run as the compose `user: "redis"` (twice
  reproduced, standalone and via `tests/scenario_redis_fixture.py
  --redis-image <candidate>`).
- Root cause: `COPY` bakes host file modes; `docker-redis/redis_access.py`
  was `0600` in the working tree, so the baked copy was unreadable by the
  non-root runtime user. The source-overlay fixture path masked this because
  bind mounts present different permission semantics.
- The `chmod 0644` fix now in `docker-redis/Dockerfile` matches the root
  cause. Verified: rebuilt candidate `crypto-ai-anal-redis:stage3-20261223-1621z-r2`
  shows `-rw-r--r--` on `/usr/local/bin/redis_access.py`, and the full
  Phase 3-1 fixture **passes** against it (authentication, grants, reader-edge
  and toolplane isolation, same-volume AOF transaction + worker-group
  survival, rollback with scenario login removal).
- Note: an earlier candidate (`…-1621z`, built minutes before the fix) is
  known-bad — do not record it as 33-1 evidence.

## 2. Registry base images pulled and digest-verified locally

Docker Desktop pulls fail in this environment (`Keychain Error -67674`) even
for public images; a local `DOCKER_CONFIG` plus an anonymous registry-API
loader (`.docker-config/registry_pull.py`, gitignored) was used instead. The
following bases are loaded locally and digest-verified, ready for 33-1 builds:

| Base | Digest (pin value) |
|---|---|
| `nousresearch/hermes-agent:latest` | `sha256:9e2becbb852d515be0261ae813bffbfc5bd0389446e90e7518f93b4d58be90a0` (matches the `.env.example` `HERMES_IMAGE` pin) |
| `redis:7.4-alpine` | `sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe` |
| `python:3.12-slim-bookworm` | `sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2` (differs from the local `python:3.12-slim` index digest — do not alias) |

All pulled bases are `linux/amd64` (the release platform); on this Apple
Silicon host they run under emulation, which is fine for staging logic but
not for latency sign-off.

## 3. Phase 3-3 runbook nits observed (for the runbook owner)

1. §6 sandbox command hard-codes `crypto-ai-anal-hermes-compute:latest`,
   while the staging override tags `crypto-ai-anal-stage33-hermes-compute:<project>`;
   the gate says "built artifacts".
2. §2 build list omits `scenario-db-init`, though `prepare` defines its
   override tag and §3 runs it — provenance would miss it unless built
   explicitly.
3. `preflight.json` claims "per-release image overrides (no production
   `:latest` tags)" as a check, but `validate_topology` never asserts the
   rendered `image:` names — documentation overstatement, not an enforced
   invariant.
4. `validate_topology` hard-codes `MARKET_SCENARIO_URL=http://market-scenarios:8070`
   while the overlay renders `…:${SCENARIO_SERVICE_PORT:-8070}` — a staging
   env with a different port fails preflight despite coherent topology.
5. `hermes_shell_check.sh` model-key selection: for `HERMES_PROVIDER=openrouter`
   it always uses `OPENROUTER_API_KEY`; the minimax branch still defaults to
   the `NOOA_API_KEY` fallback — the 33-8 "Hermes-owned credential" proof
   should explicitly exercise the `HERMES_MINIMAX_API_KEY` path.

## 4. Phase 3-1 caller inventory pointer

The external/host Redis caller inventory and per-caller authenticated
migration paths are recorded in
`docs/HERMES_STAGE3_1_CALLER_MIGRATION.md` (includes the
`.monitor/orderflow_monitor.py` patch and the host `.env`/`.secrets`
transition). The one open operator item there — VPS-side
cron/systemd/CI confirmation — is independent of 33-1…33-9.

## 5. Round-2 additions (2026-12-23 ~23:05)

- **Rotation/recreate rehearsal is now proven at fixture level**
  (`tests/scenario_rotation_fixture.py`, new): coordinated rename-rotation of
  all seven secrets, Redis recreation on the same volume, AOF + worker-group
  survival, new-credential auth for writer/probe/`scenario_reader`, explicit
  OLD-credential rejection, denials intact — passed on both the source
  overlay and the qualified candidate `…-1621z-r2`. Engine note: Docker
  Desktop/virtiofs re-resolves renamed file binds, so an un-recreated client
  kept working here; the recreate-mandatory rule is inode semantics on the
  Linux engine and stays in force. Logs: `docs/artifacts/stage3-peer/rotation_fixture_*.log`.
- **Probe latency sampler added** (`scripts/measure_probe_latency.py`,
  read-only): a loaded-host baseline (120 calls, p95 869.9 ms under
  concurrent staging/build load) is archived in
  `docs/artifacts/stage3-peer/probe_p95_baseline.json`; re-measure on the pinned
  staging stack for the 3-4 matrix rows.
- `docs/HERMES_STAGE3_1_CALLER_MIGRATION.md` status updated (inventory,
  monitor patch, rotation rehearsal done; VPS-side job confirmation and the
  host cut remain open).

## 6. Rounds 3–5 additions (release-matrix harness, all non-colliding)

- `tests/test_stage34_deadline.py` — deadline-cancellation row proven
  offline (typed error within the deadline, no compute fallback, malformed
  timeout fails safe).
- `scripts/measure_store_load.py` + baseline: live Redis 426 MB/1.37 GB
  (22.2k keys, AOF ok), PG 209 MB — AND the live base-stack Redis is still
  the PRE-AUTH store (anonymous), so the Phase 3-1 host cut has not run.
- `scripts/run_failure_matrix.py` — 9/9 calculate refusal/transport cases
  and 4/4 wall boundary cases measured against the pinned staging service
  (`market-scenarios-toolplane:8070`): domain refusals are HTTP 200 +
  `status:"refused"`; the 16 KiB wall ceiling is exact (16,385 → 413).
- `scripts/measure_freshness.py` + baseline: five namespaces advancing
  within cadence windows via the live probe.
- Evidence: `docs/artifacts/stage3-peer/` (EVIDENCE_INDEX.md + raw JSON).
- Still gated on the operator: staging Telegram token (33-5), VPS-side
  cron/systemd/CI confirmation, release window for the cadence run
  (success-path latency/load + continuity-failure cases + host `.env` cut).
