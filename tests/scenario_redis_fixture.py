"""Run the Phase 3-1 Compose Redis/network checks on disposable stores.

Run with `python3 tests/scenario_redis_fixture.py`. Needs cached images from
the base Compose stack. Defaults to binding the candidate source over those
images; `--redis-image <image>` instead tests a separately built Redis image.
Does not build, load the project's .env, expose ports, or use live data.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLIENT_IMAGE = "crypto-ai-anal-calculation:latest"
KEY = "wp31:latest:microstructure:futures:SOLUSDT:status"
STREAM = "wp31:stream:microstructure:events:futures:SOLUSDT"

_CLIENT = r'''
import asyncio, os, socket, sys
from pathlib import Path
from redis.asyncio import Redis
from redis.exceptions import AuthenticationError, NoPermissionError
from market_service.runtime import probe
from market_service.runtime.redis_store import RedisRuntimeStore

async def denied(call, error):
    try:
        await call
    except error:
        return
    raise AssertionError('expected explicit permission denial')

def reachable(host, port):
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False

async def main():
    mode, key, stream, *addresses = sys.argv[1:]
    if mode == 'toolplane':
        assert not reachable(addresses[0], 6379)
        assert not reachable(addresses[1], 5432)
        print('toolplane: cannot connect to either store address')
        return
    host = 'redis'
    if mode == 'reader-edge':
        host = 'redis-scenario-store'
        assert reachable('postgres-scenario-store', 5432)
        assert not reachable(addresses[0], 6379)
        assert not reachable(addresses[1], 5432)
    async with Redis(host=host, socket_connect_timeout=2) as bare:
        await denied(bare.ping(), AuthenticationError)
    async with Redis(host=host, username='default', password='wrong') as default:
        await denied(default.ping(), AuthenticationError)
    with Path('/run/check/scenario').open() as source:
        scenario_password = source.read().strip()
    if mode in ('base', 'after-restart', 'rollback'):
        writer = RedisRuntimeStore(f'redis://market_writer@{host}:6379/0', 'wp31')
        try:
            assert await writer.ping()
            if mode in ('after-restart', 'rollback'):
                # Redis 7.4 rechecks AOF MULTI/EXEC with its default ACL.
                # Stream XADD alone can replay even if a Lua transaction is
                # silently lost. Assert the real raw publication and group.
                assert await writer.redis.get('wp31:latest:SOLUSDT:raw')
                assert await writer.redis.xlen('wp31:stream:raw:SOLUSDT') == 1
                assert (await writer.redis.xinfo_groups(stream))[0]['name'] == 'fixture-worker'
                print('same-volume AOF: raw transaction and worker group survived')
                if mode == 'rollback':
                    async with Redis(host=host, username='scenario_reader', password=scenario_password) as reader:
                        await denied(reader.get(key), AuthenticationError)
                    print('rollback: scenario login removed, base authentication preserved')
                return
            assert await writer.redis.setex('wp31:substrate:oi:SOLUSDT:supervisor', 300, 'alive')
            await writer.publish('raw.latest', {'observed_at_ms': 12345}, ids={'symbol': 'SOLUSDT'})
            assert await writer.redis.xgroup_create(stream, 'fixture-worker', id='0', mkstream=True)
            assert await writer.redis.xadd(stream, {'payload': '{}'})
            assert await writer.redis.xreadgroup('fixture-worker', 'writer', {stream: '>'}, count=1, noack=True)
            assert await writer.redis_maxmemory_bytes() is not None
            assert await writer.redis.eval('return redis.call("GET", KEYS[1])', 1, 'wp31:latest:SOLUSDT:raw')
            for observed_key in (key, key.replace('futures', 'spot'), key.replace('SOLUSDT', 'BTCUSDT'),
                                 'wp31:latest:inference:futures:SOLUSDT'):
                assert await writer.redis.set(observed_key, '{"state":"running"}')
            await denied(writer.redis.config_set('maxmemory', '1400mb'), NoPermissionError)
        finally:
            await writer.close()
        try:
            result = await probe.dispatch('ns.read', {'namespace': 'raw.latest', 'symbol': 'SOLUSDT'})
            assert result['status'] == 'ok', result
            reader = probe.get_store().redis
            assert await reader.get(key.replace('SOLUSDT', 'BTCUSDT'))
            await denied(reader.get('wp31:latest:inference:futures:SOLUSDT'), NoPermissionError)
            await denied(reader.set(key, '{}'), NoPermissionError)
            await denied(reader.xreadgroup('fixture-worker', 'probe', {stream: '>'}), NoPermissionError)
        finally:
            await probe.close_store()
    async with Redis(host=host, username='scenario_reader', password=scenario_password) as reader:
        if mode == 'base':
            await denied(reader.get(key), AuthenticationError)
        else:
            assert await reader.get(key)
            assert await reader.xrange(stream, count=1)
            for closed in (key.replace('futures', 'spot'), key.replace('SOLUSDT', 'BTCUSDT'),
                           'wp31:latest:inference:futures:SOLUSDT'):
                await denied(reader.get(closed), NoPermissionError)
            await denied(reader.xadd(stream, {'payload': '{}'}), NoPermissionError)
            await denied(reader.xreadgroup('fixture-worker', 'scenario', {stream: '>'}), NoPermissionError)
    print(mode + ': authenticated Redis reads/writes and expected denials passed')

asyncio.run(main())
'''


def qualify(redis_image: str | None) -> None:
    project = "wp31-fixture-" + secrets.token_hex(5)
    with tempfile.TemporaryDirectory(prefix="hermes-stage31-") as name:
        folder = Path(name)
        folder.chmod(0o755)  # traverse for non-root Docker test users
        for label in ("redis-writer", "redis-probe", "redis-health", "redis-hygiene", "redis-prune",
                      "redis-scenario", "postgres-scenario"):
            secret = folder / f"{label}-password"
            secret.write_text(secrets.token_urlsafe(32) + "\n", encoding="ascii")
            secret.chmod(0o444)  # only disposable synthetic fixture values
        env = {k: v for k, v in os.environ.items() if k in (
            "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
        )}
        env.update(RUNTIME_SECRET_DIR=name, REDIS_KEY_PREFIX="wp31", POSTGRES_USER="marketflow",
                   POSTGRES_PASSWORD=secrets.token_urlsafe(32), PG_READER_PASSWORD=secrets.token_urlsafe(32))

        def run(*args: str, capture: bool = False, code: str | None = None) -> str:
            return subprocess.run(args, input=code, text=True, check=True, env=env,
                                  stdout=subprocess.PIPE if capture else None).stdout or ""

        override = folder / "fixture.yml"
        contents = "services:\n  redis:\n    ports: !reset []\n"
        if redis_image:
            contents += f"    image: {json.dumps(redis_image)}\n"
        else:
            contents += '    command: ["/bin/sh", "/usr/local/bin/redis-entrypoint.sh"]\n    volumes:\n'
            for file in ("redis_access.py", "interpret_namespaces.json", "redis-entrypoint.sh",
                         "redis_prune_local.py", "telemetry_hygiene_local.py"):
                contents += "      - " + json.dumps(f"{ROOT}/docker-redis/{file}:/usr/local/bin/{file}:ro") + "\n"
        contents += "  postgres:\n    ports: !reset []\n"
        for service in ("db-init", "poller", "ooagent", "calculation", "analysis"):
            contents += f"  {service}:\n    env_file: !reset []\n"
        contents += '  toolplane-fixture:\n    image: python:3.12-slim\n    command: ["sleep", "300"]\n    networks: [toolplane]\n'
        override.write_text(contents, encoding="utf-8")

        compose = ("docker", "compose", "--env-file", "/dev/null", "-p", project, "-f", str(ROOT / "docker-compose.yml"))
        grants = ("-f", str(ROOT / "docker-compose.scenario-grants.yml"))
        network = ("-f", str(ROOT / "docker-compose.store-reader.yml"))
        extra = ("-f", str(override))
        base, provision, isolated = compose + extra, compose + grants + extra, compose + grants + network + extra

        def client(mode: str, edge: str, *addresses: str) -> None:
            command = ("docker", "run", "--rm", "-i", "--pull", "never", "--read-only", "--network", f"{project}_{edge}",
                       "--entrypoint", "python", "-v", f"{ROOT}/market_service:/app/market_service:ro",
                       "-e", "PYTHONPATH=/app", "-e", "REDIS_KEY_PREFIX=wp31")
            if mode != "toolplane":
                command += ("-v", f"{folder}/redis-scenario-password:/run/check/scenario:ro")
            if mode in ("base", "after-restart", "rollback"):
                command += (
                    "-v", f"{folder}/redis-writer-password:/run/check/writer:ro",
                    "-v", f"{folder}/redis-probe-password:/run/check/probe:ro",
                    "-e", "REDIS_WRITER_PASSWORD_FILE=/run/check/writer",
                    "-e", "REDIS_READER_PASSWORD_FILE=/run/check/probe",
                    "-e", "PROBE_REDIS_URL=redis://interpret@redis:6379/0",
                )
            run(*command, CLIENT_IMAGE, "-B", "-", mode, KEY, STREAM, *addresses, code=_CLIENT)

        def store_addresses(edge: str) -> tuple[str, ...]:
            addresses = []
            for store in ("redis", "postgres"):
                container = run(*isolated, "ps", "-q", store, capture=True).strip()
                info = json.loads(run("docker", "inspect", "--format", "{{json .NetworkSettings.Networks}}",
                                      container, capture=True))
                addresses.append(info[f"{project}_{edge}"]["IPAddress"])
            return tuple(addresses)

        try:
            up = ("up", "-d", "--no-build", "--pull", "never", "--wait")
            run(*base, *up, "redis", "postgres", "toolplane-fixture")
            client("base", "default")
            run(*provision, *up, "redis")
            client("after-restart", "default")
            client("grants", "default")
            run(*isolated, *up, "redis", "postgres")
            client("reader-edge", "store-reader", *store_addresses("default"))
            client("toolplane", "toolplane", *store_addresses("store-reader"))
            client("after-restart", "default")
            log = run(*isolated, "logs", "--no-color", "redis", capture=True)
            assert "AOF-loading-client" not in log, "Redis logged an AOF replay error"
            run(*base, *up, "redis", "postgres")
            client("rollback", "default")
            print("Phase 3-1 Compose Redis/topology checks passed (Postgres ACLs tested separately)")
        finally:
            # Only this randomly named fixture project and its disposable volumes.
            run(*isolated, "down", "--volumes", "--remove-orphans")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-image", help="a separately built local candidate image, without source overlay")
    qualify(parser.parse_args().redis_image)
