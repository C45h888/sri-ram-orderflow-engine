# Crypto AI Analytics

Live crypto market-data system for a discretionary SOL/ETH/BTC perp trader. It
collects evidence, computes deterministic metrics, and renders an auditable
market snapshot for a human (or an analyst model) to interpret. It does **not**
place, size, or manage orders.

## Runtime layout

```text
crypto-ai-anal/
├── market_service/          # canonical package (one authority)
│   ├── clients/             #   Binance REST + WS depth client
│   ├── microstructure/      #   pure microstructure primitives + fits
│   ├── calculations/        #   deterministic substrate calculations
│   ├── market_calculation/  #   typed offline calculation operations
│   ├── analysis/            #   oi / liquidations / regime / … (pure)
│   ├── substrate_worker/    #   resident calculation workers
│   ├── analysis_worker/     #   resident analysis workers
│   ├── governance/          #   plane FSMs (legality, denials)
│   ├── runtime/             #   store adapters, contracts, probe, scope
│   ├── commands/            #   operator CLI modules (argparse)
│   └── config.py
├── hermes/                  # Hermes profile, plugins, compute service
├── db/init/001_schema.sql   # Postgres schema
├── tests/
├── Dockerfile
└── docker-compose.yml
```

`market_service/` is the single runtime authority. All former legacy
exploratory scripts have been fully migrated into it (`market_service/manifest.py`
`MIGRATIONS` records provenance) and deleted — there is no legacy tree.

**Stage 5 (2027-01-02):** the old OO/NOOA inference runtime (`nooa_harness/`,
the `ooagent` service, the `./nooa` + `nooa-market` CLI mount, the `nooa` /
`nooa-cli` dependencies and the `NOOA_*` credential fallback) is retired and
deleted. Historical records of that runtime remain under `docs/` with
`HISTORICAL` banners; retained Postgres tables and Redis namespaces stay
closed and age out under existing retention.

## Runtime paths

Docker Compose is the canonical runtime. The root `.env` is loaded by Compose;
`.env.example` is only a template and is never used directly at runtime.

```bash
# Start the canonical runtime (poller + calculation + analysis workers)
docker compose up -d

# Read the published projections through the probe (reader credentials only)
docker compose exec -T calculation python -m market_service.commands.probe_cli \
  read --namespace substrate.tape --symbol SOLUSDT --mode full

# Worker state consumer path: the typed offline calculation registry
docker compose exec -T calculation python -m market_service.commands.calculate \
  --request request.json --frame frozen.json

# Verify every canonical runtime module imports cleanly
docker compose exec -T calculation python -m market_service.commands.run_all
```

**Runtime authority split** — the surviving planes, one rule each:

```text
poller (market_service.ingest)          EGRESS
└── the only process that calls Binance (REST firehose + WS depth capture)

calculation container                   COMPUTATION
├── the only process that constructs substrate workers
├── fires on its own data cadence (blocking XREADGROUP, no timer)
└── control plane: GET /health, GET /status, POST /invoke
        ▲
        │  substrate_worker/control_client.py — the one sanctioned seam
        │
analysis container                      REDUCTION
└── reduces declared substrate projections, never re-derives raw facts

governance plane                        LEGALITY
└── FSMs own fire/publication legality with stable rule IDs

hermes (toolplane + egress + computeplane) READ / INTERPRET
├── reads published evidence through the probe (no store credentials)
├── bounded compute + wall_analysis through the isolated compute service
└── never computes published truth, never invokes, never touches an exchange
```

Worker identity on the Redis plane is `(substrate, symbol)` and never the
process, so a second process that builds a `SubstrateWorkerCore` overwrites
the live container's supervisor heartbeat (and the fire-dedupe state sharing
that key) and consumes its stream entries with `noack=True`. That is why
invocation is centralised — enforced by
`tests/test_worker_construction_boundary.py`.

**Operator commands** (repository cutover; see the
[Stage 2 runbook](docs/HERMES_MIGRATION_STAGE2.md)):

```bash
docker compose exec -T poller python -m market_service.commands.poller_control status
docker compose exec -T calculation python -m market_service.commands.probe_cli \
  read --namespace substrate.tape --symbol SOLUSDT
# Observe the next normal resident decision; this does not force the worker to fire.
docker compose exec -T calculation python -m market_service.commands.worker_control invoke SOLUSDT tape
docker compose exec -T calculation python -m market_service.commands.operator_inspect namespaces
docker compose exec -T calculation python -m market_service.commands.fit_evidence fit SOLUSDT --venue futures --interval 10 --fit-window 30
```

Operator commands are not model tools and are not exposed through Hermes.

**Offline calculations:** the Stage 2B source registry replays 21 typed
operations from saved inputs with `python -m market_service.commands.calculate
--request request.json --frame frozen.json`. See the
[operation matrix and runtime map](docs/HERMES_STAGE2B_RUNTIME_MAP.md). This
path is not deployed or exposed to Hermes.

## Shared-domain map

`market_service/manifest.py` classifies every canonical module into one shared
domain (`CLEAN_MODULES`). This is the single source of truth for the target
multi-container architecture.

| Domain | What | Modules |
|---|---|---|
| `data-access` | pulls raw evidence | `market_service.clients.*` |
| `calculation` | pure math over inputs | `calculations.substrates.*` + the `calculations.composition` root |
| `analysis` | derived interpretation | `oi`, `liquidations`, `auction`, `demand`, `regime`, `wall_migration`, `path_absorption`, `stage` |
| `monitor` | watch / summarise | (collector / long-running monitors) |

## Live JSON contract

The read surface is the runtime probe (`market_service.runtime.probe` +
`surface.py`) and, for the model, the single `market.read` tool
(`surface.tool_schemas()`): one isolated namespace per call,
`mode="view" | "manifest" | "full"`.

`null` means a source did not provide a value — it is never substituted with
zero.

## Stack

- **Binance** public REST (Spot + USD-M futures) — no API key for public data
- **Python 3.12**, deps in `requirements.txt`
- **PostgreSQL** via Docker for durable evidence and ledger storage
- **Redis 7** via Docker for latest state, streams and bounded read projections

## Stack (database)

`docker compose up --build` runs Redis, PostgreSQL, the ingest/worker
containers and Hermes. PostgreSQL is bound to `127.0.0.1:5433`; Redis is
bound to `127.0.0.1:6379` for local inspection. Redis uses AOF persistence and
capped streams. Run against your own `.env` (see `.env.example`) — `.env` is
private and gitignored.

The infrastructure adapters are in `market_service/runtime/`:

- `RedisRuntimeStore` owns latest-state keys, telemetry streams, and refresh commands.
- `PostgresRuntimeStore` owns the durable ledger connection and read boundary.
- `market_service.commands.health` checks both services.

Redis key conventions are versioned at the adapter boundary:

```text
marketflow:latest:<SYMBOL>:<SOURCE>   latest state projection
marketflow:stream:market:<SYMBOL>     append-only telemetry
marketflow:stream:commands             bounded refresh requests
marketflow:stream:results              node results
```

Redis is a live projection and stream plane; PostgreSQL remains the durable
ledger.

```bash
docker compose exec postgres psql -U marketflow -d marketflow \
  -c 'SELECT symbol, observed_at, price, spot_buy_share FROM market_snapshot ORDER BY observed_at DESC LIMIT 1;'
```

## Testing

```bash
python -m pytest tests -q
```

## Docs

- `ARCHITECTURE.md` — Phase 1 architecture (retired-runtime passages bannered)
- `docs/RUNTIME_CONFORMITY.md` — governing runtime split (CURRENT)
- `docs/CANONICAL_RUNTIME_DOCTRINE.md` — authority, state, evidence,
  determinism, and agent-boundary doctrine
- `docs/HERMES_MIGRATION_CONTRACT.md` — migration target, stages and gates
- `docs/HERMES_MIGRATION_STAGE2.md` — operator command runbook
- `docs/DOCKER_RUNTIME_VERIFICATION_DOCTRINE.md` — Docker test and acceptance
  doctrine
