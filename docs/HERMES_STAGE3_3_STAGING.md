# Hermes Phase 3-3 — pinned staging deployment and real tool proof

This is the execution runbook for the Phase 3-3 work package defined in the
[migration plan](HERMES_MIGRATION_PLAN.md#phase-3-3--pinned-staging-deployment-and-real-hermes-tool-proof).
It does not enable production, retire OOAgent, or widen the approved
`ofi_exceedance` pilot.

> **Stage 5 note (2027-01-02):** the retained `ooagent` path, `NOOA_API_KEY`
> staging var and `ooagent` service-list coupling were removed from
> `scripts/hermes_phase33_staging.py` and the Compose topology when the old
> runtime was retired. The phase record below reflects the 2026-12-23
> staging candidate.

**Status:** **COMPLETE on disposable staging (2026-12-23).** Phase 3-3
packages 33-0 through 33-9 passed on the local disposable staging project;
production enablement, production cutover, and Stage 4/5 remain separate
approval gates. The next work package is
[Phase 3-4 — release matrix and Stage 3 sign-off](HERMES_STAGE3_4_RELEASE.md).

**Execution record (2026-12-23):** packages 33-0 through 33-9 were exercised
on the disposable local project `hermes-stage33-20261223164227`:

- pinned images were built and recorded; migrations and scoped grants
  completed;
- live topology/ACL checks passed;
- the real pinned Hermes CLI reached the typed `market_scenario` handler from
  the model path, returning the expected typed refusal
  (`live_continuity_unproved`) because the staging stack had no captured tape;
- all four independent service/model switch combinations passed with the
  existing profile volume preserved, and flag-off rollback passed on a fresh
  profile volume;
- `wall_analysis` passed through `/v1/market/wall` and restored `/wall` when
  the scenario URL was removed;
- the full shell check and the Linux compute sandbox tests passed, with the
  one-off provider key removed after the check;
- the authorized Telegram operator reached the staging gateway through a
  distinct staging bot: the gateway discovered the deferred tool, called
  `market_scenario` from the real handler (HTTP 200), and delivered the typed
  response (see [telegram-proof.txt](artifacts/hermes-stage33-20261223164227/telegram-proof.txt)).

No production volumes or store credentials were used. The disposable staging
project was torn down after evidence capture. Sanitized evidence is in
`docs/artifacts/hermes-stage33-20261223164227/`.

## What Phase 3-3 includes

| Work surface | Required proof |
|---|---|
| **Pinned artifacts** | Fresh images for Redis, the four writers (`poller`, `calculation`, `analysis`, retained `ooagent`), `market-scenarios`, `hermes-compute`, and Hermes; Hermes base pinned by `@sha256:`; exact image IDs recorded. |
| **Disposable blue stack** | Explicit project name, synthetic file-backed secrets, disposable volumes, no production `.env`, and no published port for `market-scenarios`. |
| **Migration and grants** | `db-init` completes, then the owner-only `scenario-db-init` job provisions `scenario_ro`; `scenario_reader` and `scenario_ro` are authenticated and scoped. |
| **Runtime topology** | `market-scenarios` joins only `toolplane` and internal `store-reader`; Hermes joins only `toolplane`, `egress`, `computeplane`; stores keep `default`; no writer credentials or store URLs exist in Hermes or the scenario service. |
| **Real Hermes CLI proof** | Actual pinned CLI call reaches `market_scenario`, returns the complete typed envelope, echoes normalized request identity, labels expired results historical, and preserves refusal/insufficient behavior without `compute` fallback. |
| **Authorized Telegram proof** | The allowed operator account reaches the same handler and receives the typed result; the model's claimed tool list is not accepted as proof. |
| **Independent switches and rollback** | `SCENARIO_SERVICE_ENABLED` and `MARKET_SCENARIO_ENABLED` tested on/off; `market_scenario` disappears from both catalogs when off while `market_read` remains; existing and fresh profile-volume behavior verified. |
| **Wall route** | `wall_analysis` uses `/v1/market/wall` when `MARKET_SCENARIO_URL` is set; removing that URL restores the legacy `/wall` route and report contract. |
| **Credential and sandbox checks** | `hermes_shell_check` verifies the pinned built artifact, `--no-model` is model-free, Linux compute sandbox tests run in the built compute image, and Hermes uses its own credential binding with only the temporary legacy fallback. |

Phase 3-4 owns the full release matrix, load-latency measurements, failure
matrix and operator/method-owner sign-off.

## Work-package execution plan

Each package is independently reviewable and produces evidence for the
Phase 3-3 release record. Packages 4, 5 and 7 start after the deployment and
boundary gates in 2–3; package 8 runs alongside them.

| Package | Work surface | Inputs / dependencies | Acceptance gate | Status |
|---|---|---|---|---|
| **33-0 Staging contract** | Disposable env, synthetic secrets, four-overlay topology validation, Hermes credential binding | Repository integration (`RUNTIME_ENV_FILE`, `HERMES_MINIMAX_API_KEY`, staging script, shell-check flags) | `preflight.json` is `preflight_pass`; no production `.env` path; no bare `:latest` Hermes base | **Implemented** |
| **33-1 Pinned artifacts** | Fresh Redis, four-writer, `market-scenarios`, `hermes-compute`, and Hermes images | Approved release SHA; pinned Hermes base digest | Exact image IDs/digests recorded; Hermes label matches configured base | **Open** |
| **33-2 Disposable stack** | Explicit project, disposable volumes, synthetic file-backed secrets, migration/grant order | 33-0 pass; staging host and release window | `db-init` and `scenario-db-init` complete; service health without production volumes | **Open** |
| **33-3 Topology and auth proof** | Runtime network membership, no published scenario port, reader-only credentials, anonymous/write/closed-read denials | 33-2 complete | Rendered config and live inspections match; Redis/Postgres authenticated reader checks pass | **Open** |
| **33-4 Real CLI proof** | Actual pinned CLI invocation through `market_read` and `market_scenario` | 33-3 pass; staging model credential | Handler execution observed; typed envelope/request echo/expiry/refusal behavior accepted; no `compute` fallback | **Open** |
| **33-5 Authorized Telegram proof** | Allowed Telegram operator reaches the same handler | 33-4 path; staging bot token and allowed user ID | Actual handler call and typed response observed; tool list claim not accepted as proof | **Open** |
| **33-6 Switches and rollback** | Independent service/model flags, catalog absence, existing/fresh profile-volume rollback | 33-4 and 33-5 | All four flag combinations pass; `market_scenario` disappears when off; `market_read` remains; volumes preserved | **Open** |
| **33-7 Wall route proof** | `wall_analysis` via `/v1/market/wall`, then legacy `/wall` after URL removal | 33-2 and 33-3; isolated compute image | Both routes exercised; legacy wall-report contract restored | **Open** |
| **33-8 Shell and sandbox** | Artifact-pinned shell check, model-free `--no-model`, Linux compute sandbox tests, credential fallback | 33-1 images | Shell check and Linux sandbox checks pass in built artifacts; no legacy-only dependency remains | **Open** |
| **33-9 Evidence and handoff** | Consolidated release record and Phase 3-4 handoff | 33-1 through 33-8 | Image IDs, transcripts, denials, rollback and open failures recorded; no production cutover implied | **Open** |

The critical path is **33-0 → 33-1 → 33-2 → 33-3 → 33-4 → 33-6 → 33-9**.
Telegram proof (33-5), wall-route proof (33-7) and shell/sandbox checks (33-8)
can proceed in parallel once their stated dependencies are met.

## Integration landed for this phase

- `docker-compose.yml` routes service `env_file` entries through
  `${RUNTIME_ENV_FILE:-.env}` so a staging project can set its own env file
  without mounting production `.env`.
- The Hermes minimax binding uses `${HERMES_MINIMAX_API_KEY:-${NOOA_API_KEY:-}}`;
  new bindings should set `HERMES_MINIMAX_API_KEY`. The NOOA key remains only
  as the documented temporary fallback.
- `scripts/hermes_phase33_staging.py` prepares a private staging directory,
  synthetic secrets and an explicit staging env, then renders all four
  overlays through Compose and validates the Phase 3-3 topology invariants.
- `scripts/hermes_shell_check.sh` accepts `--env-file` and `--project`,
  checks the digest-pinned Hermes base and built-image label, and keeps the
  `--no-model` path free of model calls.
- `tests/test_stage33_staging.py` pins preparation and negative topology
  checks. It does not replace the live staging proof.

## 1. Prepare the disposable staging project

Run from the repository root with Docker access to the staging engine. Use a
new project name and never point at production volumes or a production `.env`.

```sh
export STAGE_DIR="$(mktemp -d /tmp/hermes-stage33.XXXXXX)"
export STAGE_PROJECT="hermes-stage33-$(date -u +%Y%m%d%H%M%S)"
export HERMES_PIN="$(grep '^HERMES_IMAGE=' .env.example | cut -d= -f2-)"

python3 scripts/hermes_phase33_staging.py prepare \
  --dir "$STAGE_DIR" \
  --project "$STAGE_PROJECT" \
  --hermes-image "$HERMES_PIN" \
  --scenario-service off \
  --market-scenario off

python3 scripts/hermes_phase33_staging.py preflight \
  --env-file "$STAGE_DIR/staging.env" \
  --project "$STAGE_PROJECT" \
  --record "$STAGE_DIR/preflight.json"
```

The generated env contains blank provider/Telegram keys and synthetic store
passwords. Never copy production secret values into it. When a real model
proof is required, supply the staging model credential only to the staging
Compose process; do not read it from the production `.env`.

If the host shell has exported production variables such as `HERMES_IMAGE` or
`POSTGRES_PASSWORD`, clear them before invoking Compose directly. Compose
shell variables take precedence over `--env-file`.

```sh
export STAGE33="$STAGE_DIR/stage33.sh"
```

`stage33.sh` runs Compose with only Docker connection basics plus the generated
staging env, includes the per-release `images.override.yml`, and never passes
an ambient production variable through. The generated env also assigns free
loopback host ports and per-release image tags so staging does not collide with
the normally running stack.

## 2. Build and record the pinned candidate set

```sh
"$STAGE33" build --pull \
  redis db-init poller calculation analysis ooagent market-scenarios \
  hermes hermes-compute
"$STAGE33" images
```

Record the image IDs, digests and build provenance in the Phase 3-3 release
record. The Hermes base must remain digest-pinned; the local release tag does
not make a moving `:latest` base acceptable.

## 3. Migrate, grant, and start the isolated services

```sh
"$STAGE33" up -d redis postgres
"$STAGE33" run --rm db-init
"$STAGE33" run --rm scenario-db-init
"$STAGE33" up -d calculation market-scenarios
```

Start `poller`, `analysis` and the retained `ooagent` path only when the
staging run is approved to use exchange connectivity. The scenario service and
probe are read-only; none of these steps should create writer access for
Hermes.

## 4. Verify topology and boundaries

Check rendered membership, published ports and environment independently of a
healthy container status:

```sh
"$STAGE33" config --format json > "$STAGE_DIR/rendered-compose.json"
docker network inspect "${STAGE_PROJECT}_toolplane"
docker network inspect "${STAGE_PROJECT}_store-reader"
docker inspect "$("$STAGE33" ps -q market-scenarios)" \
  --format '{{json .NetworkSettings.Networks}} {{json .Config.Env}}'
docker inspect "$("$STAGE33" ps -q hermes)" \
  --format '{{json .NetworkSettings.Networks}} {{json .Config.Env}}'
```

Confirm all of the following in the release evidence:

- `market-scenarios` is on `toolplane` and `store-reader` only, has no
  published port, is read-only, drops all capabilities, and has no writer URL
  or default-network membership.
- Hermes is on `toolplane`, `egress` and `computeplane` only, has no store
  credential, no Compose secret, and no store network membership.
- The stores remain reachable from their scoped reader endpoints with
  authentication enforced; anonymous Redis and unauthenticated/write/closed
  reads are denied.
- `SCENARIO_SERVICE_ENABLED=false` refuses the service, and
  `MARKET_SCENARIO_ENABLED=false` removes `market_scenario` from both the CLI
  and Telegram catalogs while `market_read` still works.

## 5. Prove real CLI, Telegram, rollback, and wall routes

Run the switch matrix in this order, recreating only the affected service
after changing its flag:

1. service off / model registration off;
2. service on / model registration off;
3. service off / model registration on (typed call returns a stable service
   error; no `compute` fallback);
4. service on / model registration on.

Use the actual pinned CLI and an allowed Telegram operator account. Record the
typed request, normalized echo, snapshot, coverage, sources, status/reason and
expiry/historical label. Verify the server/plugin handler was invoked rather
than trusting a model's claimed tool list.

For rollback, keep the same `hermes_data` profile volume, turn
`MARKET_SCENARIO_ENABLED` off, recreate Hermes, and verify both tool catalogs
drop `market_scenario` while `market_read` remains. Repeat with a fresh
profile volume. Never delete the store volumes.

Exercise `wall_analysis` with `MARKET_SCENARIO_URL` present and confirm the
request reaches `/v1/market/wall`. Then run it without the URL and confirm the
legacy `/wall` path and wall-report contract are restored.

## 6. Run artifact, shell, and Linux sandbox checks

```sh
# Let hermes_shell_check.sh drive the same four-overlay project as staging.
export COMPOSE_FILE="docker-compose.yml:docker-compose.scenario-grants.yml:docker-compose.store-reader.yml:docker-compose.scenario-service.yml:$STAGE_DIR/images.override.yml"
export COMPOSE_PROFILES="scenario-grants"

./scripts/hermes_shell_check.sh \
  --env-file "$STAGE_DIR/staging.env" \
  --project "$STAGE_PROJECT" \
  --no-model

docker run --rm --network none -i \
  --entrypoint python crypto-ai-anal-hermes-compute:latest \
  -IB - < tests/test_compute_sandbox.py
```

Run the full model-enabled shell check only after supplying the staging
credential to that process. Confirm `--no-model` performs no `-z` model call
and still verifies the built artifact label against the digest-pinned base.

## 7. Evidence and handoff

Attach to the release record:

- project name, staging env path (not values), redacted rendered config and
  preflight JSON;
- exact image IDs/digests for every candidate and the Hermes base;
- migration and grant job outputs, health/readiness results, and the scoped
  reader/writer denial checks;
- CLI and authorized Telegram transcripts (redact credentials) plus the
  observed typed envelopes;
- independent switch matrix, existing/fresh profile-volume rollback results,
  wall-route rollback result, shell check and sandbox test output;
- any failed proof left open.

After these pass, hand the measured load/failure matrix and sign-off to
Phase 3-4. Do not start Stage 4 cutover, enable production, add other
operations/horizons, retire OOAgent, or move `compute` into the store-connected
service from this runbook.
