# Hermes migration — Stage 2 operator runbook

This records the repository-side operator handoff, the offline Stage 2B
workflow and the Stage 2C continuity decision. The commands below do not call the
NOOA CLI/engine or fall back to it. The old commands, `ooagent` service,
model/analyst workflow and historical data are retained. No deployment, reader
grant, store migration, HTTP route or scenario-tool registration is part of
this change.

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
and does not contain this source. Docker qualification is pending; Hermes,
live admission and production acquisition remain separate gates.

## 2C — Continuity decision

```sh
docker compose exec -T calculation python -m market_service.commands.capture_coverage \
  --lookback-minutes 30 --symbol SOLUSDT --venue futures
```

Use one captured pair. The report has separate Redis transition/quote samples
and Postgres durable observations, with the retained predecessor before the
requested start, capture-state age, observed non-running transitions or
malformed rows, sample caps, durable quote edges, observation holes and
receive-minus-exchange timestamps. Redis stream IDs and capture observer time
are not exchange time. PG sample and edges share a read-only snapshot; the
two stores are **not** an atomic snapshot. The report requires existing
`PROBE_REDIS_URL` and `READER_DATABASE_URL` and never uses writer credentials.

**Current live gate: closed.** With the current capture format the best
possible report is `unknown` / `live_eligible: false` (exit `2`); source
failures are `error` (exit `1`). Oldest retrievable time, healthy current
status, absence of retained gap rows and consecutive-looking best quotes
cannot prove an exact historical interval. Known holes degrade the evidence;
no holes in a sample do not make eligible windows. `proven_continuous_from_ms`
and `eligible_closed_windows` remain null, not zero. No live scenario path
was enabled.

### Ingest follow-up: verifiable capture continuity and retention

**Owner:** ingest/data-plane maintainer. **Blocks:** live Stage 2C sign-off,
not operator release or offline development. This is the repository tracking
item; no external ticket or deployment is assumed.

1. Persist verifiable segment/epoch boundaries (including bootstrap, restart,
   gap and any unconfirmed persistence), a stable ordered source reference,
   and a committed coverage watermark for the replay-relevant quote path.
   A futures raw frame links `pu` to the previous frame's `u`; best-quote
   events can legitimately skip update IDs. A reader must detect missing raw
   or quote persistence, not impose consecutive IDs on best-quote transitions.
2. Retain a predecessor plus quality evidence for the supported lookback at
   measured peak event rates, bound read/clock skew and retention lag, and
   count only eligible closed windows at the real requested interval. Lost
   transition appends, trimmed starts, restarts, partial writes and storage
   races must yield unknown or known degradation, never apparent exactness.
3. Rehearse fail/recover on disposable stores. Then measure the actual pilot
   pair over representative windows and share evidence with the operator and
   methods owners before deciding what live operations to advertise. The
   15m/10s OFI minimum is 119 eligible closed buckets plus boundaries and fit;
   a four-path 4h midpoint request needs more than 16h of coverage including
   its boundary context. Those are requirements, not observations.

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

- Python 3.12.16, no network or provider keys: **2,023 passed, 1 skipped** with
  the retained legacy tests (prior `89c8537`: **1,972 passed, 1 skipped**).
  A separate neutral pytest run passed **177 tests** with the old package
  physically omitted and imports of NOOA and provider SDKs blocked. The test
  reset no longer imports the engine during collection or execution of a
  neutral test.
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
- The same fixture exposed **65** durable quote rows, a recent `running`
  observer status and a retained predecessor. The continuity report still
  returned `unknown` and null eligible coverage, as intended. A separate
  scheduled-plane rehearsal advanced REST, derivatives, governed tape/OI,
  regime and WS capture against fixture exchange inputs. Neither run proves
  production retention, freshness, continuous tape, or an SLA.

For focused regression in a Python 3.12 environment with the project
dependencies and pytest installed:

```sh
python -m pytest -q tests/test_stage2_*.py tests/test_calc_control_plane.py \
  tests/test_control_client.py tests/test_worker_construction_boundary.py \
  tests/test_poller_symbols.py tests/test_probe_surface.py tests/test_plane_governance.py
```
