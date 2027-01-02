# Hermes migration — Stage 2 operator runbook

This records the repository-side operator handoff, the offline Stage 2B
workflow and the Stage 2C continuity decision. The commands below do not call the
NOOA CLI/engine or fall back to it. The old commands, `ooagent` service,
model/analyst workflow and historical data are retained. Stage 2C includes
migration and reader-role definitions in source; that is not evidence that the
live database has been migrated or granted access. No live scenario HTTP route
or Hermes scenario-tool registration is included in this Stage 2 record; the
later Phase 3-1 store-access and Phase 3-2 calculator work are tracked in
[HERMES_STAGE3_1_STORE_ACCESS.md](HERMES_STAGE3_1_STORE_ACCESS.md) and
[HERMES_STAGE3_2_CALCULATOR.md](HERMES_STAGE3_2_CALCULATOR.md), still disabled
by default and not production-deployed.

## Source and deployment status

Read-only Compose check on 2026-12-23 (+05:30), with repository baseline
`ab4115d`. This is a deployment snapshot, not a release sign-off.

| Area | In the repository | In the inspected running stack |
|---|---|---|
| **2A operator cutover** | New owner-scoped operator commands and resident-worker invocation. | The running `calculation` image did not contain `market_service.commands.worker_control`; do not assume the new invocation CLI or cutover is live. |
| **2B offline calculations** | Typed `market_calculation` engine and offline `calculate` command. | Neither module was in the running `calculation` image. No Hermes scenario tool is exposed. |
| **2C continuity** | `ab4115d`: durable capture provenance, proof and bounded probe series, migration/reader-role definitions, plus Hermes runtime map, doctrine, identity and tool schema updates. | The continuity module was absent in `poller` and `calculation`. The running Hermes doctrine and market schema matched `375a6a1`, before the continuity additions. Database revision, grants and pilot coverage were not verified. |
| **Hermes model route** | Separate OpenRouter support in `375a6a1`; not part of 2A–2C. | Hermes v1.0.8 rendered `provider: openrouter` and `default: z-ai/glm-5.3-flash`. This is the configured default, not proof about every session override. |
| **Wall-report format** | Separate [Hermes profile change and rollout](HERMES_WALL_REPORT_RUNBOOK.md). | The inspected doctrine had no wall-report template. The wall-report change itself does not redeploy or change the model. |

Recheck image/module and rendered-profile evidence at release time. Container
health alone does not show that a new revision is running.

## 2A — Command handoff

All `exec` examples assume the relevant service is already running. Shell
access to that service is the operator boundary; none of these operations is
available as a Hermes or Telegram tool.

| Old operator verb | Canonical command module | Compatibility and ownership |
|---|---|---|
| `market poller scope/status/set/reset` (and scope inspection) | `poller` → `poller_control scope`, `status`, `set SYMBOL[,SYMBOL...]` or `reset` | Separate configured/observed REST and WS panes. `poller.active` → `POLL_SYMBOLS` → `SYMBOLS` controls REST, including derivative warming; capture comes from `MICROSTRUCTURE_SYMBOL` and `MICROSTRUCTURE_VENUE`. Only `set` and `reset` mutate the REST key. Scope can succeed before projections arrive; status fails if either projection is unavailable. A stored timestamp is not a health verdict. |
| `market read`, `substrate-read`, `substrate read` | `calculation` → existing `probe_cli read --namespace NAME …`; `health` checks configured store connections | Use one bounded namespace per call (e.g. `raw.latest`, `substrate.tape`, `analysis.regime`). Preserve nulls and the probe's existing status/exit contract. The probe uses the reader configuration only. It is not a drop-in JSON wrapper for legacy aggregate/worker-list consumers. |
| `market substrate invoke [SYMBOL] [WORKERS...]` | `calculation` → `worker_control invoke [SYMBOL] [WORKERS...]` | HTTP uses `calculation-control` and `CALC_CONTROL_PORT`, not the host-venv URL. Dispatch selects the configured resident worker's next normal decision; no forced compute, extra group read, or new worker/group. Honor defer and normal fire gates, including strict PG. A well-formed report can be zero-fire (read `reports` and `dispatch_ticket`); rejected/unreachable is nonzero with no local fallback. |
| `market store namespaces`, `market telemetry status/read` | `calculation` → `operator_inspect namespaces`, `telemetry status`, `telemetry read --plane PLANE --owner OWNER --subject-id ID [--subject-type TYPE] [--limit N]` | Namespace inventory is static and store-free. Telemetry is ordinary operator read access, bounded to one subject and at most 500 events; the existing PG read returns the oldest bounded slice. Does not rebuild a projection or purge a key. |
| `market microstructure fit/evidence` | `calculation` → `fit_evidence fit`, `evidence`, `recover` | Durable PG first; exact-ID recovery from the immutable row; compare-and-set the one Redis projection without overwriting a newer one. Fits are diagnostics, **not** continuity-qualified or Route B inputs. |
| `market target build/score` | Local or `calculation` → `target build`, `target score` | Same pure methods; local files/stdin only. Build is separate from later settlement. Canonical/legacy export shapes supported; unresolved outcomes are not imputed as misses. |
| Stored `market inference read/answer --run-id` | `calculation` → `run_archive read|answer SYMBOL --venue VENUE --run-id UUID` | Exact scoped Postgres row only. JSON `answer_text` retains the frozen text (including whitespace) or null; no latest, Redis, or legacy renderer fallback. Uses the operator `DATABASE_URL`, not `interpret_ro`. |
| `store purge-legacy`, telemetry `--rebuild`, `microstructure interpret`, new `inference run`, inference history, memory | **No cutover here** | Purge/rebuild remain explicit legacy maintenance, not ordinary reads. Legacy analyst and broader archive commands remain unchanged until a later decision. No new historical/memory ledger. |

`probe_cli` and `health` keep their own contracts. Other commands emit JSON on
stdout for valid requests that return a document. CLI syntax errors (and
worker transport errors) can use stderr. In general `0` is a successful read
or command, `1` a store/operation failure or unavailable status, `2` invalid
arguments (coverage also uses it for no live admission), and `3` is an
exact miss/insufficient fit for `fit_evidence`, or an exact miss for
`run_archive`. Zero fires do not imply a rejected HTTP request.

### Common operations

```sh
docker compose exec -T poller python -m market_service.commands.poller_control status
docker compose exec -T calculation python -m market_service.commands.probe_cli \
  read --namespace substrate.tape --symbol SOLUSDT --mode full
docker compose exec -T calculation python -m market_service.commands.operator_inspect \
  telemetry read --plane calculation --owner tape --subject-id SOLUSDT --limit 50
docker compose exec -T calculation python -m market_service.commands.worker_control invoke SOLUSDT tape
```

### Fit publication and recovery

```sh
docker compose exec -T calculation python -m market_service.commands.fit_evidence \
  fit SOLUSDT --venue futures --interval 10 --fit-window 30
docker compose exec -T calculation python -m market_service.commands.fit_evidence \
  evidence SOLUSDT --venue futures --evidence-id "$EVIDENCE_ID"
# If Redis publication was unconfirmed after PG committed:
docker compose exec -T calculation python -m market_service.commands.fit_evidence \
  recover SOLUSDT --venue futures --evidence-id "$EVIDENCE_ID"
docker compose exec -T calculation python -m market_service.commands.probe_cli \
  read --namespace micro.evidence --symbol SOLUSDT --venue futures --mode full
```

- Fit uses the actual capture pair, not the REST poller override. Compose
  passes `OPERATOR_CAPTURE_SYMBOL`/`OPERATOR_CAPTURE_VENUE` from the ingest
  config to `calculation`; those variables don't configure scheduled workers.
- Uses 10/15/30s buckets and 15/30/60m lookback. An optional `--tick-size`
  asserts the frozen tick; it cannot override it. This is a bounded Redis
  quote-tail fit, with visible truncation/coverage, excluded observed
  degradation and no fabrication of closed intervals. Core fit math is reused;
  the versioned fit policy/identity and eligibility are stricter than the old
  publisher. A thin available history is not a claim of full lookback coverage.
- In source, `operator-fit-v2` binds the immutable evidence ID to the scored
  queue-only flows as well as the closed intervals. Identical total flow can
  conceal different sensitivity fits. Existing IDs remain exact-readable.
  Recompute from the original tape before comparing sensitivity results.
  See [calculation accuracy](CALCULATION_ACCURACY.md) for method boundaries.
- Postgres is authoritative. Repeat publication/recovery uses the exact
  durable document; on `kept_newer`, the requested row is still durable but
  not current in Redis. A failed PG commit never authorizes a Redis write.
  `evidence --latest` is explicitly separate from exact lookup; `--redis-fallback`
  is opt-in on a PG latest miss only, not on errors or exact misses.
- Do not run old and new fit publishers concurrently on the same pair during
  rollout: the legacy process does not use the atomic comparison. Confirm the
  actual publishing owner, cadence and one-writer cutover order first.

### Offline target exchange

```sh
docker compose exec -T calculation python -m market_service.commands.target \
  build - --symbol SOLUSDT --venue futures --target 150 --invalidation 140 --horizon 15m \
  < as-of-tape.json > hypothesis.json
docker compose exec -T calculation python -m market_service.commands.target \
  score --input - < score-bundle.json
```

The score bundle is `{"hypotheses": <hypothesis or legacy export>, "tape":
<separate later tape>, "spans": <optional explicit degraded spans>}`. The
equivalent local-file form is `score --hypotheses FILE --tape FILE [--spans FILE]`.
With separate flags at most one input is `-`; other paths must be visible in
the container. Keep the anchor/predecessor with the later tape. A missing
legacy `published_at_ms` is reported as `assumed_as_of`, not verified issuance.
This is offline evaluation; outcome censoring (e.g. pending, incomplete, gap,
ambiguous, or late) is distinct from an observed price outcome.

## 2B — Offline frozen calculations

The 21-operation registry is implemented in `market_service/market_calculation`.
Use the candidate source with Python 3.12:

```sh
python -m market_service.commands.calculate --request request.json --frame frozen.json
```

The command validates the request first, verifies the saved tape and optional
fit-history bundle, and returns a single typed result without opening a store.
The [runtime map and acceptance matrix](HERMES_STAGE2B_RUNTIME_MAP.md) explain
how to construct inputs, interpret each operation and score a midpoint export
on separate later tape. The running calculation image still uses `ticks-v1`
and does not contain this source. Isolated Docker qualification is recorded
in [HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md); Hermes,
live admission and production acquisition remain separate gates.

## 2C — Continuity decision

```sh
docker compose exec -T calculation python -m market_service.commands.capture_coverage \
  --lookback-minutes 30 --interval-seconds 10 --symbol SOLUSDT --venue futures
```

Use one captured pair. The report keeps Redis transition/quote and bounded
Postgres legacy diagnostics, and adds the authoritative durable continuity
proof from `capture_segments`, `capture_frames`, `capture_transitions` and
the provenance columns on `microstructure_event_tape`. The proof requires
one uninterrupted open segment covering the requested window plus an exact
predecessor quote, contiguous raw-frame and quote sequences, valid raw
`pu`/update-id chain and frame-to-quote links, running quality transitions
with no gap/restart/reconnect inside the window, and passing clock/skew and
retention bounds. PG proof reads use one read-only snapshot; Redis samples
are supplementary diagnostics, not proof, and the two stores are **not** an
atomic snapshot. The report requires existing `PROBE_REDIS_URL` and
`READER_DATABASE_URL` and never uses writer credentials.

Exit codes: `0` only for a `proven` proof (`live_eligible: true`); `2` for
`unknown` or `degraded` (including scope refusal and the fail-closed case);
`1` for source/operational `error`. `proven_continuous_from_ms`,
`proven_through_ms`, `eligible_closed_windows` and
`eligible_closed_buckets` (10/15/30s) are null unless the requested window is
proven — zero is never substituted for unknown. The report includes the
versioned policy bounds and exact findings (for example
`window_starts_before_segment`, `raw_frame_sequence_gap`,
`frame_quote_link_broken`, `non_running_transition_observed`,
`capture_commit_stale`, `reader_clock_skew`, `non_exact_quote_quality`).

**Live calculation route remains closed.** The data plane can now prove or
degrade capture coverage at the operator surface, but no HTTP calculation
service or Hermes scenario tool exists until Stage 3. Before advertising live
operations the Gate 0 pilot measured the actual SOLUSDT futures pair: 1.98
frames/quote transitions per second, exchange→receive lag `-74..+843 ms`,
commit lag `1..53 ms`, observer/DB skew `-34..-1 ms`, ~15.2 MB/hour and about
0.73 GB projected over the 48h retention horizon; `capture_coverage
--lookback-minutes 20 --interval-seconds 10` returned proven with 119 closed
10s buckets, while a 30-minute lookback correctly stayed degraded. Full
evidence is in [HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md).
The 4h midpoint case needs at least 16h of continuous history plus boundary
context; the 21.7-minute pilot explicitly does not qualify it yet (requires
~15.6h more continuous history before that scope may be advertised).

**Hermes shell context.** The model reaches the new durable data only through
`market_read`→probe with `READER_DATABASE_URL`; no Postgres credentials are
given to Hermes. The read surface exposes three bounded, newest-first series
alongside `tape`: `capture_segments` (segments, boundaries, committed
watermarks, policy config), `capture_frames` (raw frame/update-id chain,
clocks, quote link) and `capture_transitions` (durable quality states).
`hermes/profile/HERMES.md`, `SOUL.md`, `skills/market-doctrine/SKILL.md` and
the generated `hermes/plugins/market/schemas.json` teach the model how to
read, cite and qualify these fields, including that legacy NULL-provenance
tape rows are unproven and that Redis stream tails/status are not continuity
proof. `db/reader_role.sql` grants SELECT only on the declared continuity
tables and keeps closed tables denied.

### Ingest continuity implementation and Gate 0 evidence

The Stage 2C implementation now persists segment/epoch boundaries (bootstrap,
restart, reconnect, gap, persistence recovery and unconfirmed persistence), a
stable raw frame sequence and quote sequence with committed watermark, and
durable quality transitions. Capture commits each applied raw frame
transactionally with an optional best-quote transition and the watermark;
Redis projections are published after the durable commit. A durable failure
rotates the segment and never advances proof continuity. Named evidence
queries detect missing raw or quote persistence without imposing consecutive
Binance update IDs on best-quote events.

**Gate 0 evidence completed:** the disposable-store fail/recover rehearsal
(clean proof, Redis projection loss, gap, restart, unconfirmed persistence,
missing raw frame/quote persistence) and the real pilot-pair measurement are
recorded in [HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md).
The 15m/10s OFI requirement of at least 119 eligible closed buckets plus
boundary coverage was observed in the 20-minute pilot proof; a four-path 4h
midpoint request still needs more than 16h of eligible history including
boundary context and was not observed in this pilot. It remains explicitly
out of live-advertised scope until that history gate is met. Live route,
production deployment and Stage 3 isolation/credential/tool gates remain
closed; fixture and pilot results are not production readiness or external
SLA sign-off.

### Phase 2C deployment rehearsal, bounded proof and pilot scope (closed 2026-12-23)

The rehearsal required by 2C ran on the deployed `harness-crypto-analysis`
stack with its existing volumes and is recorded in
[HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md#3-phase-2c-deployment-rehearsal-bounded-proof-and-pilot-scope):

- **2C-1:** migration `0021_capture_continuity` applied **before** reader
  grants (db-init chain); fresh poller/calculation/db-init/hermes images
  deployed; `interpret_ro` proven able to read the capture series while all
  four closed tables stay denied; the real `market_read` handler read
  `capture_segments` through the probe with no store credentials; the
  rendered Hermes profile/schema teach the continuity series; the durable
  watermark advanced across the deployed segment and a real
  `restart` boundary landed in the ledger.
- **2C-2:** proof is now window-scoped (`capture-continuity-v2` /
  `capture-continuity-evidence-v2`): the reader aggregates only the
  requested window seeded by its predecessor, transitions are read per
  segment (pair-wide history can no longer exhaust the 512 bound), and
  `MICROSTRUCTURE_RETENTION_HOURS` (default 48) enforces the retention the
  Gate 0 figure only projected. The first live prune removed 22,012 legacy
  tape rows; pruned history fails closed. Full suite:
  **2,176 passed, 2 skipped** in an isolated container.
- **2C-3:** approved live scope is the **15m/10s OFI pilot only** on
  SOLUSDT futures, gated per attempt on `capture_coverage
  --lookback-minutes 20 --interval-seconds 10` returning `proven`, with
  explicit pilot windows `fit_window_minutes=20` /
  `distribution_lookback_minutes=20` (119 closed 10s buckets = 30 rolling
  windows). Offline 30m/120m defaults are not covered by pilot evidence.
  The 4h midpoint is deferred: ≥16h eligible history plus boundary context
  (~114k quote rows vs the 50k-row frame cap) needs a framing/segmentation
  change first. The live calculation route stays closed until Stage 3.

## Release and rollback boundary

No deployed callers were switched. Before deploying the operator cutover,
verify external cron/systemd/CI/runbooks, exact JSON/exit consumers, fit
scheduler ownership, and release/rollback owner and image IDs. Do not silently
feed one-namespace or JSON archive output to legacy aggregate/raw-text
consumers. The preserved `./nooa`, `nooa-market` and `ooagent` command mount
remain explicit compatibility/rollback paths (and continue to serve the
unmigrated analyst workflow). To roll back the resident `/invoke` semantics,
restore the previous compatible calculation image/config and command wiring,
not the old CLI alone. No volume or table rollback is required; do not purge
fitted evidence or historical runs as part of a rollback.

The operator request does not add heartbeat writes or change the existing
scheduled dedupe logic. The previously recorded
[heartbeat/dedupe key issue (R-1)](consolidation/C_workers.md) remains separate;
this rehearsal does not certify exact-once scheduled fires.

## Repository verification

- **Gate 0 qualification (2026-12-23, source `ab4115d`):** fresh candidate
  image build/run passed the full suite in an isolated container:
  **2,152 passed, 1 skipped, 312 subtests passed**. Seeded Postgres fit
  reads, byte-identical 21-operation replay, maximum bounds/latency, offline
  import/network isolation, disposable Redis+Postgres fail/recover, and a
  21.7-minute live SOLUSDT futures pilot (proven 119 closed 10s buckets,
  ~1.98 events/s, ~0.73 GB/48h projected) are recorded in
  [HERMES_STAGE2_QUALIFICATION.md](HERMES_STAGE2_QUALIFICATION.md). The 4h
  midpoint history gate (16h+) was not reached by the pilot and remains an
  explicit limitation; live route and Stage 3 remain closed.
- Compose configuration was rendered with different REST (`BTCUSDT`), WS
  (`ETHUSDT/spot`) and resident (`SOLUSDT`) scopes and port `18041`. The
  maintenance capture identity followed ingest, not the REST or resident
  scope. The verification did not start the deployed Compose project.
- On a disposable internal Docker network with real Redis and migrated
  Postgres, CLI subprocesses ran with OOAgent omitted. REST override set/reset
  left WS capture unchanged. The private control alias on `18041` returned
  both a quiet zero-fire report and one resident fire with a matching strict-PG
  ledger row. The Redis consumer was unchanged; a disabled worker was rejected.
- The fit committed durably even when the read-only Redis ACL refused
  projection. Exact recovery succeeded with the writer, an identical repeat
  did not change the projection, and a recovery of the older ID kept the newer
  projection. Exact wrong-scope and blank IDs did not return latest. The
  existing `market_read` handler returned the projected ID via the actual
  probe. Operator telemetry read the durable event; the exact archive
  returned a stored null answer without rendering.
- Before Stage 2C, the same fixture exposed **65** durable quote rows, a
  recent `running` observer status and a retained predecessor and the
  continuity report returned `unknown` as intended. After Stage 2C, the Gate
  0 disposable-store and pilot rehearsals above prove/degrade continuity
  fail-closed and record the pilot measurements; they still do not prove
  production retention, freshness or an SLA.

For focused regression in a Python 3.12 environment with the project
dependencies and pytest installed:

```sh
python -m pytest -q tests/test_stage2_*.py tests/test_calc_control_plane.py \
  tests/test_control_client.py tests/test_worker_construction_boundary.py \
  tests/test_poller_symbols.py tests/test_probe_surface.py tests/test_plane_governance.py
```
