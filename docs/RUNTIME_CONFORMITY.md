# Runtime Conformity Doctrine — OO Agent vs Hermes Shell

Status: **CURRENT.** This file is the single source of truth for the runtime
split as running now (2027-01-02). When this file conflicts with an older
doc, this file wins. Older docs are kept for provenance but must carry a
`SUPERSEDED` / `HISTORICAL` banner that points here.

The [Hermes migration contract](HERMES_MIGRATION_CONTRACT.md) describes the
target after OOAgent retirement. Stage 5 (remove the old runtime) is complete
in the repository (2027-01-02): Runtime A below is **RETIRED** — its source
package, `ooagent` service, `./nooa`/`nooa-market` mount, `nooa`/`nooa-cli`
dependencies and NOOA credential fallback are deleted. Runtime B and the
deterministic worker planes are the surviving runtime; retained legacy data
stays closed (§2). This is repo-side retirement only: deployment cutover,
store retention and credential rotation remain operator decisions.

## 1. The two runtimes (plus one deferred)

### Runtime A — OO Agent (`market_service/nooa_harness/` + `ooagent` service)

**Status: RETIRED (Stage 5, 2027-01-02).** The package, service, CLI mount,
SDK dependencies and credential fallback were removed. The historical
description below records what the retired runtime did; nothing in the tree
runs it, imports it or reads its credentials.

- Entry: `inference_runner.run_inference_once()` — one `WakeEnvelope` -> one
  cycle. No loop, no worker, no chat. CLI `market inference run/answer/read`
  is the only trigger.
- Loop: `engine/core/runner.py::OUTER_SEQUENCE`
  `wake -> comprehension -> plan_bound_acquisition -> evidence -> reasoning
  -> validation -> output`. FSM (`engine/fsm.py`) + `gates.py` + `controller.py`
  authorize every tool call. The LLM proposes; deterministic boundaries dispose.
- Tools: `calc.*` (`calc.ofi.intervals, calc.depth.average,
  calc.forward.join/fit/distribution/forecast, calc.price.delta,
  calc.hypothesis.test, calc.discipline.audit, calc.scenario.evaluate`) plus
  internal `ns.read / memory.recall`. It CALLS deterministic workers, never
  hand-computes their outputs.
- Output: `engine/core/answer.py` composes THE ANSWER, frozen to
  `canonical_output` (Postgres) + `inference.latest` (Redis projection).
  `answer_text + gate_data + conformance + delivery` is the record of truth.
- Credentials: full-RW `DATABASE_URL`, full `REDIS_URL`, `CALC_CONTROL_URL`,
  `NOOA_API_KEY`. Lives on the default compose network only.
- Never does: chat, Telegram, web Q&A, multi-turn operator dialogue.

### Runtime B — Hermes Interpretation Shell (`hermes/` + the probe door on `calculation`)

The operator interaction shell. Reads published evidence, explains it.
Never infers canonically.

- Identity: `hermes/profile/SOUL.md` + doctrine skill
  `hermes/profile/skills/market-doctrine/SKILL.md` + runtime map
  `hermes/profile/HERMES.md`.
- Model entry: `market.read` (registered as `market_read`) in
  `hermes/plugins/market/`. Isolated reads go through the probe's bounded
  `POST /tool/ns.read` route with `view`/`manifest`/`full`/`describe` modes
  and optional `fields` selection for latest views. The raw probe route,
  Python helper/tooling package, and `execute_code` have been removed from
  the runtime. `market_read` is the only model-facing market data path.
- CLI and Telegram compute: `compute` runs small, user-requested calculations
  over explicit JSON values, with no data access. The Hermes plugin allows the
  `telegram` and `cli` surfaces only and requires a successful data
  `market_read` receipt from the same session and turn. Python runs only in
  the `hermes-compute` container, in a fresh syscall-restricted process. It
  has no probe/store credentials, persistent mounts, filesystem or network
  syscalls. Results are derived working, not published evidence.
- Wall analysis sibling: `wall_analysis` is registered in the same `compute`
  plugin and `market_compute` toolset for CLI and Telegram, with the same
  receipt and surface gates. It fetches bounded wall slices through the
  probe from the trusted plugin and sends a closed typed request to the
  isolated compute service, which runs trusted wall operations in a locked
  worker (no model code, no probe/store network or credentials). Results
  carry source ages/status and derived metrics; published wall products stay
  published evidence.
- Probe: pure read surface, no writes, calculations, or cycle trigger. It
  uses `PROBE_REDIS_URL` (`interpret`) and `READER_DATABASE_URL`
  (`interpret_ro`), with no fallback to `REDIS_URL` / `DATABASE_URL`.
- Hosting: the probe and calculation control still share the calculation
  process, but bind **different addresses**. `CALC_CONTROL_BIND_HOST`
  resolves the default-network alias `calculation-control`; `PROBE_BIND_HOST`
  resolves the toolplane alias `calculation-probe`. Both must resolve to
  distinct addresses when the embedded probe is enabled. Publishing the
  control port on host loopback is not what isolates it from toolplane.
  This separates the sockets, not the process or its environment.
- Readable: 47 Redis namespaces (`substrate.*` + `analysis.*` latest+events,
  `raw.latest/stream`, `derivatives.latest/stream`, `micro.*`) + 3 Postgres
  series (`substrate`, `evidence`, `tape`).
- Closed by construction: `inference.*`, `governance.*`, `telemetry.*`,
  `agent.*`, `poller.*`, `raw.dedupe`, `*.supervisor` (Redis) +
  `canonical_output`, `agent_memory`, `governance_ledger`,
  `runtime_telemetry_event`, `analyst_briefing` (Postgres).
  `db/reader_role.sql` proves this at boot: closed tables unreadable by
  `interpret_ro`, `default_transaction_read_only = on`.
- Networks/env (post-consolidation): `calculation` on `[default, toolplane]`
  hosts the door and holds BOTH the worker RW creds (`REDIS_URL`,
  `DATABASE_URL`) and the door's reader creds (`PROBE_REDIS_URL`,
  `READER_DATABASE_URL` — distinct env names so the door cannot inherit the
  write path). `hermes` on `[toolplane, egress, computeplane]` holds a
  `MARKET_PROBE_URL` (`http://calculation:${PROBE_PORT:-8050}`), a private
  `HERMES_COMPUTE_URL`, and model/Telegram credentials, not store passwords.
  Only the Hermes client and the credential-free compute ingress join the
  internal `computeplane`; the worker cannot use its network sockets.
  It cannot resolve redis/postgres; the former `interpret-read` internal
  network is gone (redis/postgres sit on `default` only, which hermes never
  joins). The ingest plane (`poller`) runs the REST firehose and the WS
  depth capture as one container (`market_service/ingest.py`); the reader
  role converges inside the `db-init` one-shot
  (`market_service/commands/reader_role.py` executing `db/reader_role.sql`).
- May do: `market_read`, bounded CLI/Telegram `compute`, sibling
  `wall_analysis` (derived wall metrics), `web_search/extract`, own notes,
  clarifying questions.
- Never does: trigger an inference cycle, write to Redis/Postgres, or read OO
  conclusions (`inference.*` / `canonical_output`), or run gateway-local code.

### Deferred C — CodeAct NOOA (explicitly NOT active)

`CodeActStrategy`, controller+specialists suite, `MarketRunEnvelope`,
`SpecialistReport`/`AnalystBriefing`, `GROUP_MAP`/`GroupEnvelope`,
autonomous wake plane, `harness --nooa market analyst/briefing/memory`.
Design material is preserved in `docs/nooa-kb/` and the specs named in §4,
but nothing in Runtime A or B may import it, trigger it, or depend on its
names. Re-introduction is a separate proposal with its own sandbox,
credential, and network review. Until then, any CodeAct name in a CURRENT
doc is a bug.

## 2. The semantic boundary (no shared inference work)

1. Inference authority belonged to Runtime A. With Runtime A retired
   (Stage 5) there is no inference owner in the live runtime. Hermes never
   consumes `inference.*` / `canonical_output`, never triggers a cycle,
   never writes memory/governance/telemetry; the retained legacy data stays
   closed.
2. Interaction authority belongs SOLELY to Runtime B. OO never serves chat,
   Telegram, web Q&A, or multi-turn dialogue. Its CLI returns one frozen
   answer document per invocation.
3. Calculations belong to deterministic workers + OO tool calls. Hermes
   computes only derived working (labelled derived, inputs shown) and the
   normalisation always wins on disagreement.
4. The probe is the enforcement point, not the schema enum. Server-side
   `surface.require_readable()` + PG role + Redis ACL + `internal: true`
   networks are the boundary. Prompt text is UX.

Code proof (re-verified 2027-01-02, Stage 5 retirement):

- The `nooa_harness/` package, `ooagent` service, `./nooa` launcher,
  `nooa-market` script, `nooa`/`nooa-cli` dependencies and `NOOA_*` env
  bindings are deleted; `market_service/runtime/tooling/` owns the extracted
  replay/tool dispatch seam (memory tools excised) and
  `market_service/runtime/freshness.py` owns `evaluate_freshness`; shell
  holds zero `nooa_harness` / `DATABASE_URL` / `REDIS_URL` references outside
  comments.
- `docker-compose.yml` (post-Stage-5): `ooagent` removed; `calculation` on
  `[default, toolplane]` with RW worker creds + the door's reader creds, and
  distinct listener aliases on the two networks; `hermes` on
  `toolplane+egress+computeplane`, with no store URL and Hermes-owned
  `MINIMAX_API_KEY` only; no `market-probe`, `microstructure-capture`,
  `db-reader-init`, or `interpret-read` anywhere.

## 3. Documentation status convention (use these banners verbatim)

- `Status: CURRENT.` — normative now. Listed in §4 keep-list.
- `Status: SUPERSEDED by docs/RUNTIME_CONFORMITY.md.` — do not follow for
  runtime questions. Kept for provenance. Listed in §4 archive-list.
- `Status: HISTORICAL.` — a phase record (§11-§14 style). Read as "what we
  tried", not "what runs".
- `Status: DEFERRED (CodeAct).` — design only, not wired to any runtime.

Every SUPERSEDED/HISTORICAL/DEFERRED file must link here in its first 10
lines. No CURRENT file may cite a SUPERSEDED name (`MarketRunEnvelope`,
`AnalystBriefing`, `SpecialistReport`, `GroupEnvelope`, `GROUP_MAP`,
`CodeActStrategy`, `--analyze` collated pipeline) as if live.

## 4. Prune / keep (explicit)

**Resolved at Stage 5 (2027-01-02):** the `ARCHITECTURE.md` invocation-plane
keep item, the `nooa_harness/README.md` rewrite item, the `docker-compose.yml`
comment rewrite item, and the `STATE_CHARTER_SPEC.md` SpecialistReport
jurisdiction fix below are superseded by the retirement; the Invocation
plane passage and `docs/NOOA_RUNTIME_AUDIT.md` now carry `Status: HISTORICAL.`
banners, and `nooa_harness/` no longer exists.

Keep as CURRENT (this file wins on conflict; fix cross-refs only):

- `docs/CANONICAL_RUNTIME_DOCTRINE.md` (canonical output, state charter,
  governance boundary, gate substrate)
- `docs/NOOA_RUNTIME_AUDIT.md` ("not the older analyst-suite or CodeAct")
- `docs/CLI_ANSWER_SURFACE_PLAN.md` (LANDED record)
- `docs/STATE_CHARTER_SPEC.md` (§8 needs SpecialistReport/AnalystBriefing
  fix — jurisdiction is historical there)
- `docs/NESTED_LOOP_SPEC.md` (already SUPERSEDED-bannered, entry point
  `InferenceEngine.narrate_cycle`)
- `docs/SYSTEM_AUDIT_LATEST.md` (drift map §A-01)
- `docs/HERMES_RUNTIME_INTEGRATION.md` §§15+ (decoupled: `inference.*` +
  `canonical_output` closed) + prompt stack (SOUL/SKILL, HERMES.md frozen)
- `ARCHITECTURE.md` Invocation-plane passage only
  (`inference_runner.run_inference_once`, `acquire_manual_wake`); rest per
  rewrite-list below
- `market_service/runtime/surface.py`, `probe.py`, `history.py`,
  `db/reader_role.sql`, `docker-compose.yml` (code is CURRENT)

Rewrite (banner now, full rewrite next pass):

- `ARCHITECTURE.md` §§Runtime topology / Specialized group envelopes —
  still present `pipeline.run_cycle`, `GROUP_MAP`, `GroupEnvelope`, suite
  four-specialists+controller as live. Mark HISTORICAL, keep Invocation
  plane + poller/calculation/analysis as CURRENT.
- `docs/RUNTIME_DATA_AUTHORITY.md` §§Output surface / Topology —
  `MarketRunEnvelope` as canonical ledger, `harness --analyze` pipeline.
  Mark HISTORICAL for those sections.
- `market_service/nooa_harness/README.md` body — lists
  `agents.py/suite.py/runner.py` (absent) + analyst/briefing as live.
  Header disclaimer exists; body must be replaced with live tree +
  `inference_runner`/`answer`/`read` only.
- `docker-compose.yml` comments — the consolidation landed (2026-12-16):
  `market-probe` folded into `calculation` (probe door in-process,
  `PROBE_REDIS_URL` reader binding), `microstructure-capture` folded into
  `poller` (`market_service/ingest.py`), `db-reader-init` folded into
  `db-init` (`market_service/commands/reader_role.py`), `interpret-read`
  network removed. Stale pre-fold references in older docs are HISTORICAL.

Archive (move to `docs/archive/` + SUPERSEDED banner, never delete
provenance; NOT done in this pass — list only):

- `docs/NOOA_HARNESS_ARCHITECTURE.md` (whole: envelope + suite + CodeAct)
- `docs/nooa-inference-handoff.md` (whole: staged P1→P6, `InferenceArtifact`,
  19 tools, autonomous wake — pre-`CanonicalOutput`)
- `docs/Planne-based-audit-finidngs.md` (per SYSTEM_AUDIT §A-05)
- `docs/PASS2_KEYSTONE_PIVOT_SPEC.md`, `docs/B3_NOOA_HOST_VECTORS.md`
  (retired envelope/CodeAct as active)
- `docs/HERMES_RUNTIME_INTEGRATION.md` §§1.3/6.1/12/14 consuming-era
  snapshots (`canonical_output` readable, `inference.*` readable) — keep
  file in place, banner sections HISTORICAL; extract to archive only if
  file is ever split.

Delete: nothing with provenance value. `docs/nooa-kb/from-*` scrapes stay
segregated from runtime authority per `SYSTEM_AUDIT_LATEST.md` §A-06.

## 5. Conformity checks (run after every split edit)

```bash
# retired runtime absent from the runtime tree (only the negative preflight
# guard in scripts/hermes_phase33_staging.py may mention NOOA_API_KEY)
rg -n "nooa_harness|nooa_cli|ooagent|NOOA_API_KEY|NOOA_MODEL" market_service hermes \
  docker-compose.yml Dockerfile requirements.txt pyproject.toml || true
# code boundary still holds
rg -n "MARKET_PROBE_URL|from hermes|runtime\.probe|runtime\.surface" market_service || true
rg -n "DATABASE_URL|REDIS_URL|nooa_harness|canonical_output" hermes --glob '!profile/HERMES.md' || true
# docs no longer present retired names as live (CURRENT files only)
rg -n "MarketRunEnvelope|SpecialistReport|CodeActStrategy|GROUP_MAP|GroupEnvelope" ARCHITECTURE.md docs/CANONICAL_RUNTIME_DOCTRINE.md docs/RUNTIME_CONFORMITY.md
# live tests (Docker qualification image)
python -m pytest tests/test_probe_surface.py tests/test_probe_tools.py tests/test_hermes_profile.py -q
```
