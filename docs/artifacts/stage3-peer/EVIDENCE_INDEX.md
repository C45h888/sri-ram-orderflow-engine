# Stage 3 peer-session evidence index (2026-12-23)

## Redis candidate r2 (fixed Dockerfile, chmod 0644)
image_id=sha256:facead789cc511906d1a12ef25b40a6f9e5faa9fb949821af61b590aaffcb05e arch=amd64
null

fixture verdict:
same-volume AOF: raw transaction and worker group survived
grants: authenticated Redis reads/writes and expected denials passed
reader-edge: authenticated Redis reads/writes and expected denials passed
same-volume AOF: raw transaction and worker group survived
same-volume AOF: raw transaction and worker group survived
rollback: scenario login removed, base authentication preserved
Phase 3-1 Compose Redis/topology checks passed (Postgres ACLs tested separately)

## Base images pulled by digest (anonymous registry API)
PIN_DIGEST=sha256:9e2becbb852d515be0261ae813bffbfc5bd0389446e90e7518f93b4d58be90a0
PIN_DIGEST=sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
redis_candidate_r2: sha256:facead789cc511906d1a12ef25b40a6f9e5faa9fb949821af61b590aaffcb05e (amd64)
app_candidate_pre_fix_tree: sha256:91b135921701351dab898201c4e148b075e7d5729bb2fbd54236691b11659ab2 (superseded - built minutes before the chmod fix landed)

## Probe p95 baseline (Phase 3-4 matrix row)

`scripts/measure_probe_latency.py` (new, read-only) sampled 120 `ns.read`
`raw.latest` view calls against the running base-stack probe door
(`calculation:8050` on the toolplane network): 120/120 HTTP 200, envelope
`ok` 120/120, p50 77.7 ms / p95 869.9 ms / p99 3062.1 ms / max 4973.2 ms.
Caveat: measured while the Phase 3-3 staging project and its builds ran
concurrently on the same host, so this is a loaded-host baseline, not the
quiet reference (previous quiet baseline: p95 8.03/6.23 ms over 12 calls).
Re-measure on the pinned staging stack per the 3-4 matrix.

## Phase 3-1 rotation/recreate rehearsal (new fixture)

`tests/scenario_rotation_fixture.py` (new) — coordinated rotation of all
seven file-backed secrets by rename, then Redis recreation on the same
volume, on both the source-overlay image and the qualified candidate
`crypto-ai-anal-redis:stage3-20261223-1621z-r2`:

- seed publication + worker group survive the rotation cut (AOF recovery);
- NEW credentials authenticate for writer, probe and `scenario_reader`;
- the OLD credential is explicitly rejected after the cut (engine-independent
  security property);
- writer `CONFIG SET` denied, scenario writes/group reads denied;
- engine note (Docker Desktop/virtiofs): an un-recreated long-running client
  transparently re-resolved the renamed bind path and still authenticated —
  the runbook's "recreate so clients see the new inode" requirement is
  inode-semantics (Linux engine) behavior; recreation remains mandatory;
- no `AOF-loading-client` errors in the Redis log.

## Store-load baseline (Phase 3-4 matrix row)

`scripts/measure_store_load.py` (new, read-only, in-container probes only)
sampled the running base stack: Redis 426.07M / 1.37G
(allkeys-lru), keys=22181,expires=22049,avg_ttl=2455019637,subexpiry=0, AOF
1/ok, RDB ok;
Postgres 209 MB with top tables
{k: v['live_rows'] for k, v in list(s['postgres']['tables'].items())[:3]}. NOTE: the
live base-stack Redis is still the PRE-AUTH store (probe reports anonymous) —
the Phase 3-1 host cut has not happened. Raw sample:
`docs/artifacts/stage3-peer/store_load_baseline.json`.


## Live failure/refusal matrix — first execution (Phase 3-4 rows 7/8)

`scripts/run_failure_matrix.py` (new) ran 9 transport/identity/size cases
against the PINNED Phase 3-3 staging service (`market-scenarios-toolplane:8070`):
**9/9 passed**. Key contract confirmation: domain
refusals (wrong pair/venue/horizon) arrive as **HTTP 200 with the full
versioned envelope carrying `status: "refused"`** — refusal is an answer,
not a transport error; only content-type/unreadable/unknown-operation are
HTTP 400 and oversized is 413 `invalid_request_size`. Case latencies
0.5–33.9 ms. Continuity-bearing cases (stale anchor, open gap,
non-exact quality, missing predecessor, capped tape) still require the
seeded cadence run.


## Wall-limit boundary evidence (Phase 3-4 wall row, partial)

`run_failure_matrix.py --wall` against the pinned staging service:
**4/4 passed**. The 16 KiB request ceiling is exact —
16,385 bytes → HTTP 413 "wall_analysis request exceeds configured limit"
(~208 ms); exactly 16,384 bytes passes the size check and fails content
validation as a typed HTTP 200 error (boundary is `> limit`, not `>=`).
Malformed JSON → 400; wrong content-type → 400 `invalid_content_type`. The
wall ACCEPT path (a real bounded request computing levels/balance) still
needs live book data from the cadence run. Raw:
`wall_boundary_matrix_staging_service.json`; calculate matrix re-confirmed
9/9 on the same script version.

## Round-7 regression check (cross-workstream integration)

Both Phase 3-1 fixtures re-run against the CURRENT tree (including the
Phase 3-3 compose edits: `RUNTIME_ENV_FILE` routing, host-port variables):
rotation/recreate rehearsal PASSED and the Redis/topology fixture PASSED.
The 3-1 rehearsal chain stays green as the 3-3 integration lands.


## Refusal-path latency distribution (Phase 3-4)

`run_failure_matrix.py --latency-samples 150` (new mode) against the pinned
staging service: **p50 0.4 ms / p95 0.9 ms /
max 45.4 ms** over 150 wrong-pair refusal calls, all
`symbol_not_captured`. The refusal path's overhead floor is sub-millisecond
at p95; the max outlier (~45 ms) is host scheduling noise.
