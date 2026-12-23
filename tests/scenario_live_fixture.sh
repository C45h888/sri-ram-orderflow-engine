#!/usr/bin/env bash
# Disposable PG16 fixture for the phase 3-2 live adapter. Unix sockets only,
# no Compose project, no network, no live credentials or production volumes.
set -euo pipefail

root=$PWD
test -f "$root/tests/test_stage3_live_scenario_pg.py"
docker_host=${SCENARIO_LIVE_TEST_DOCKER_HOST:-unix:///var/run/docker.sock}
case "$docker_host" in
    unix:///*) ;;
    *) printf '%s\n' 'Fixture Docker host must be a local Unix socket' >&2; exit 1 ;;
esac
test -S "${docker_host#unix://}"
docker_config=$(mktemp -d)
engine() { docker --config "$docker_config" --host "$docker_host" "$@"; }
pg_image=${SCENARIO_LIVE_TEST_POSTGRES_IMAGE:-postgres:16-alpine}
python_image=${SCENARIO_LIVE_TEST_PYTHON_IMAGE:-harness-crypto-analysis-db-init:latest}
fixture="scenario-live-fixture-$$-$RANDOM"
socket_volume=
pg_container=
cleanup() {
    if [[ $pg_container =~ ^[a-f0-9]{64}$ ]]; then engine rm -fv "$pg_container" >/dev/null; fi
    if [[ $socket_volume == "$fixture" ]]; then engine volume rm "$socket_volume" >/dev/null; fi
    rmdir "$docker_config"
}
trap cleanup EXIT

socket_volume=$(engine volume create --label purpose=scenario-live-disposable "$fixture")
test "$socket_volume" = "$fixture"
export POSTGRES_PASSWORD=owner-fixture-only-not-secret
pg_container=$(engine run -d --pull never --network none \
    --env POSTGRES_PASSWORD --env POSTGRES_DB=scenario_live_fixture \
    --env 'POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256 --auth-host=scram-sha-256' \
    --mount "type=volume,source=$socket_volume,target=/var/run/postgresql" \
    --mount "type=bind,source=$root/db/init,target=/docker-entrypoint-initdb.d,readonly" \
    "$pg_image" -c listen_addresses=)
unset POSTGRES_PASSWORD

for attempt in $(seq 1 120); do
    if engine logs "$pg_container" 2>&1 | awk '
        /PostgreSQL init process complete/ { done = 1 }
        done && /ready to accept connections/ { ready = 1 }
        END { exit !ready }
    '; then break; fi
    if [[ $attempt == 120 ]]; then engine logs "$pg_container"; exit 1; fi
    sleep 1
done

engine run --rm --pull never --network none --workdir /app --entrypoint python \
    --env SCENARIO_LIVE_TEST_SOCKET_DIR=/scenario-pg-fixture-socket \
    --mount "type=volume,source=$socket_volume,target=/scenario-pg-fixture-socket" \
    --mount "type=bind,source=$root/market_service,target=/app/market_service,readonly" \
    --mount "type=bind,source=$root/db,target=/app/db,readonly" \
    --mount "type=bind,source=$root/tests/test_stage3_live_scenario_pg.py,target=/app/test_stage3_live_scenario_pg.py,readonly" \
    "$python_image" -m unittest -v test_stage3_live_scenario_pg
