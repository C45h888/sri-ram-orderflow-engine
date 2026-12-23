#!/usr/bin/env bash
# Run from repo root. Uses only cached images, disposable volumes and Unix
# sockets. It does not use Compose, read .env, pull images, or publish a port.
# macOS Docker Desktop: SCENARIO_PG_TEST_DOCKER_HOST=unix://$HOME/.docker/run/docker.sock
set -euo pipefail

root=$PWD
test -f "$root/tests/test_scenario_pg_role.py"
docker_host=${SCENARIO_PG_TEST_DOCKER_HOST:-unix:///var/run/docker.sock}
case "$docker_host" in
    unix:///*) ;;
    *) printf '%s\n' 'Fixture Docker host must be a local Unix socket' >&2; exit 1 ;;
esac
test -S "${docker_host#unix://}"
docker_config=$(mktemp -d)
engine() { docker --config "$docker_config" --host "$docker_host" "$@"; }
pg_image=${SCENARIO_PG_TEST_POSTGRES_IMAGE:-postgres:16-alpine}
python_image=${SCENARIO_PG_TEST_PYTHON_IMAGE:-harness-crypto-analysis-db-init:latest}
fixture="scenario-pg-fixture-$$-$RANDOM"
socket_volume=
pg_container=
cleanup() {
    if [[ $pg_container =~ ^[a-f0-9]{64}$ ]]; then engine rm -fv "$pg_container" >/dev/null; fi
    if [[ $socket_volume == "$fixture" ]]; then engine volume rm "$socket_volume" >/dev/null; fi
    rmdir "$docker_config"
}
trap cleanup EXIT

socket_volume=$(engine volume create --label purpose=scenario-reader-disposable "$fixture")
test "$socket_volume" = "$fixture"
export POSTGRES_PASSWORD=owner-fixture-only-not-secret
pg_container=$(engine run -d --pull never --network none \
    --env POSTGRES_PASSWORD --env POSTGRES_DB=scenario_role_fixture \
    --env 'POSTGRES_INITDB_ARGS=--auth-local=scram-sha-256 --auth-host=scram-sha-256' \
    --mount "type=volume,source=$socket_volume,target=/var/run/postgresql" \
    --mount "type=bind,source=$root/db/init,target=/docker-entrypoint-initdb.d,readonly" \
    "$pg_image" -c listen_addresses= -c log_statement=all -c log_min_duration_statement=0)
unset POSTGRES_PASSWORD

for attempt in $(seq 1 120); do
    # Skip the transient server used by the official image's initialization.
    if engine logs "$pg_container" 2>&1 | awk '
        /PostgreSQL init process complete/ { done = 1 }
        done && /ready to accept connections/ { ready = 1 }
        END { exit !ready }
    '; then break; fi
    if [[ $attempt == 120 ]]; then engine logs "$pg_container"; exit 1; fi
    sleep 1
done

engine run --rm --pull never --network none --workdir /app --entrypoint python \
    --env SCENARIO_PG_TEST_SOCKET_DIR=/scenario-pg-fixture-socket \
    --mount "type=volume,source=$socket_volume,target=/scenario-pg-fixture-socket" \
    --mount "type=bind,source=$root/market_service/commands/scenario_reader_role.py,target=/app/market_service/commands/scenario_reader_role.py,readonly" \
    --mount "type=bind,source=$root/db/scenario_reader_role.sql,target=/app/db/scenario_reader_role.sql,readonly" \
    --mount "type=bind,source=$root/db/reader_role.sql,target=/app/db/reader_role.sql,readonly" \
    --mount "type=bind,source=$root/tests/test_scenario_pg_role.py,target=/app/test_scenario_pg_role.py,readonly" \
    "$python_image" -m unittest -v test_scenario_pg_role

# Prove neither the synthetic scenario password nor its verifier appears even
# with verbose built-in Postgres statement logging in the isolated fixture.
logs=$(engine logs "$pg_container" 2>&1)
if awk '
    /reader-fixture-|SCRAM-SHA-256\$/ { found = 1 }
    END { exit !found }
' <<< "$logs"; then
    printf '%s\n' 'Fixture found credential material in PostgreSQL logs' >&2
    exit 1
fi
