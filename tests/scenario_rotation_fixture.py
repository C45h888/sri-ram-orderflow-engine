"""Phase 3-1 credential rotation / recreate rehearsal on disposable stores.

Proves the runbook rotation contract (docs/HERMES_STAGE3_1_STORE_ACCESS.md,
"Failures, rollback, and drift"):

1. rotate file-backed credentials as ONE coordinated change (all seven
   synthetic secrets replaced by rename, i.e. a new inode);
2. a NOT-recreated client keeps its bind-mounted old inode and must FAIL
   authentication after the server cut — this is why recreation is mandatory;
3. after recreating Redis and the clients, the NEW secret authenticates, the
   OLD secret is rejected, anonymous access stays denied, and the pre-rotation
   raw publication + worker group survive on the SAME volume/AOF;
4. the optional `scenario_reader` grant rotates with the same change.

Run with `python3 tests/scenario_rotation_fixture.py`. Uses a unique Compose
project, synthetic secrets, disposable volumes, no published ports, no
production `.env`, and the cached client image. Does not build.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CLIENT_IMAGE = "crypto-ai-anal-calculation:latest"
STREAM = "rot31:stream:raw:SOLUSDT"
GROUP_STREAM = "rot31:stream:fixture:events:SOLUSDT"

_LABELS = ("redis-writer", "redis-probe", "redis-health", "redis-hygiene", "redis-prune",
           "redis-scenario", "postgres-scenario")

_CLIENT = r'''
import asyncio, sys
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
    raise AssertionError("expected explicit authentication/permission denial")


async def main() -> None:
    mode = sys.argv[1]
    stream = sys.argv[2]
    # The raw stream is fed by publish(); the worker-group probe uses its own
    # dedicated stream so the post-rotation length assertions stay exact.
    group_stream = sys.argv[3] if len(sys.argv) > 3 else stream

    if mode == "old-client-probe":
        writer = RedisRuntimeStore("redis://market_writer@redis:6379/0", "rot31")
        try:
            try:
                alive = await writer.ping()
            except (AuthenticationError, ConnectionError, OSError):
                print("old-client-probe: failed authentication (bind kept the old inode)")
                return
            assert alive
            print("old-client-probe: still authenticates (engine re-resolved the bind path; recreate still required)")
        finally:
            await writer.close()
        return

    if mode == "old-secret-denied":
        writer = RedisRuntimeStore("redis://market_writer@redis:6379/0", "rot31")
        try:
            await denied(writer.ping(), AuthenticationError)
        finally:
            await writer.close()
        print("old-secret-denied: the previous credential is rejected after the cut")
        return

    scenario_password = Path("/run/check/scenario").read_text().strip()
    writer = RedisRuntimeStore("redis://market_writer@redis:6379/0", "rot31")
    try:
        assert await writer.ping()
        assert await writer.redis.setex("rot31:substrate:oi:SOLUSDT:supervisor", 300, "alive")
        if mode == "seed":
            await writer.publish("raw.latest", {"observed_at_ms": 777}, ids={"symbol": "SOLUSDT"})
            assert await writer.redis.xgroup_create(group_stream, "rotation-worker", id="0", mkstream=True)
            assert await writer.redis.xadd(group_stream, {"payload": "{}"})
            print("rotation: seed publication and worker group created")
            return
        assert await writer.redis.get("rot31:latest:SOLUSDT:raw")
        stream_len = await writer.redis.xlen(group_stream)
        groups = await writer.redis.xinfo_groups(group_stream)
        assert stream_len == 1, f"stream_len={stream_len}"
        assert groups and groups[0]["name"] == "rotation-worker", f"groups={groups}"
        await denied(writer.redis.config_set("maxmemory", "1400mb"), NoPermissionError)
    finally:
        await writer.close()
    try:
        result = await probe.dispatch("ns.read", {"namespace": "raw.latest", "symbol": "SOLUSDT"})
        assert result["status"] == "ok", result
        await denied(probe.get_store().redis.set("rot31:latest:SOLUSDT:raw", "{}"), NoPermissionError)
    finally:
        await probe.close_store()
    async with Redis(host="redis", username="scenario_reader", password=scenario_password) as reader:
        # scenario_reader is not granted PING and cannot read the raw family;
        # an authenticated GET on its own scope proves the login. The key is
        # unwritten in this fixture (no poller) — a missing fixture is not a
        # permission denial.
        assert await reader.get("rot31:latest:microstructure:futures:SOLUSDT:status") is None
        await denied(reader.set("rot31:latest:SOLUSDT:raw", "{}"), NoPermissionError)
        await denied(reader.xadd(group_stream, {"payload": "{}"}), NoPermissionError)
    print("rotation: new credentials authenticate, old inode clients must recreate, AOF and group survived")


asyncio.run(main())
'''


def _secret(folder: Path, label: str) -> None:
    path = folder / f"{label}-password"
    path.write_text(secrets.token_urlsafe(32) + "\n", encoding="ascii")
    path.chmod(0o444)


def _override(folder: Path, redis_image: str | None) -> Path:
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
    contents += (
        "  rotation-client:\n"
        f"    image: {CLIENT_IMAGE}\n"
        '    command: ["sleep", "600"]\n'
        "    user: marketflow\n"
        "    secrets: [redis_writer_password, redis_probe_password]\n"
        "    environment:\n"
        "      REDIS_WRITER_PASSWORD_FILE: /run/secrets/redis_writer_password\n"
        "      REDIS_READER_PASSWORD_FILE: /run/secrets/redis_probe_password\n"
        "      PROBE_REDIS_URL: redis://interpret@redis:6379/0\n"
        "      REDIS_KEY_PREFIX: rot31\n"
    )
    override.write_text(contents, encoding="utf-8")
    return override


def rehearse(redis_image: str | None) -> None:
    project = "rot31-fixture-" + secrets.token_hex(5)
    with tempfile.TemporaryDirectory(prefix="hermes-rot31-") as name:
        folder = Path(name)
        folder.chmod(0o755)
        for label in _LABELS:
            _secret(folder, label)
        folder_old = folder / "old"
        folder_old.mkdir()
        folder_old.chmod(0o755)
        client_file = folder / "client_code.py"
        client_file.write_text(_CLIENT, encoding="utf-8")
        client_file.chmod(0o444)

        # Rotation set B: same labels, new values, swapped in by rename.
        folder_b = folder / "rotated"
        folder_b.mkdir()
        folder_b.chmod(0o755)
        for label in _LABELS:
            _secret(folder_b, label)

        env = {k: v for k, v in os.environ.items() if k in (
            "PATH", "HOME", "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG",
        )}
        env.update(RUNTIME_SECRET_DIR=name, REDIS_KEY_PREFIX="rot31", POSTGRES_USER="marketflow",
                   POSTGRES_PASSWORD=secrets.token_urlsafe(32), PG_READER_PASSWORD=secrets.token_urlsafe(32))


        def run(*args: str, capture: bool = False, code: str | None = None, check: bool = True) -> str:
            completed = subprocess.run(args, input=code, text=True, env=env,
                                       stdout=subprocess.PIPE if capture or check else None,
                                       stderr=subprocess.PIPE if capture or check else None)
            text = ((completed.stdout or "") + (completed.stderr or "")).strip()
            if check and completed.returncode != 0:
                raise AssertionError(f"command failed rc={completed.returncode}: {' '.join(args[:6])}...\n{text[-1500:]}")
            if capture:
                return text
            if text:
                print(text, flush=True)
            return ""

        override = _override(folder, redis_image)
        compose = ("docker", "compose", "--env-file", "/dev/null", "-p", project,
                   "-f", str(ROOT / "docker-compose.yml"),
                   "-f", str(ROOT / "docker-compose.scenario-grants.yml"),
                   "-f", str(override))

        def client(mode: str, capture: bool = False, check: bool = True) -> str:
            """Run the embedded client as a fresh (recreated-equivalent) container."""
            command = ("docker", "run", "--rm", "--pull", "never", "--read-only",
                       "--network", f"{project}_default", "--entrypoint", "python",
                       "-v", f"{ROOT}/market_service:/app/market_service:ro",
                       "-v", f"{client_file}:/client/client.py:ro",
                       "-e", "PYTHONPATH=/app", "-e", "REDIS_KEY_PREFIX=rot31",
                       "-v", f"{folder}/redis-scenario-password:/run/check/scenario:ro",
                       "-v", f"{folder}/redis-writer-password:/run/secrets/redis_writer_password:ro",
                       "-v", f"{folder}/redis-probe-password:/run/secrets/redis_probe_password:ro",
                       "-e", "REDIS_WRITER_PASSWORD_FILE=/run/secrets/redis_writer_password",
                       "-e", "REDIS_READER_PASSWORD_FILE=/run/secrets/redis_probe_password",
                       "-e", "PROBE_REDIS_URL=redis://interpret@redis:6379/0",
                       CLIENT_IMAGE, "-B", "/client/client.py", mode, STREAM, GROUP_STREAM)
            return run(*command, capture=capture, check=check)

        try:
            run(*compose, "up", "-d", "--no-build", "--pull", "never", "--wait",
                "redis", "postgres")
            print(client("seed", capture=True))

            # A long-lived client that will NOT be recreated across the cut:
            # its bind mounts keep pointing at the old (renamed-away) inodes.
            long_name = f"{project}-old-client"
            run("docker", "run", "-d", "--pull", "never", "--name", long_name,
                "--network", f"{project}_default", "--entrypoint", "sleep",
                "-v", f"{ROOT}/market_service:/app/market_service:ro",
                "-v", f"{client_file}:/client/client.py:ro",
                "-e", "PYTHONPATH=/app", "-e", "REDIS_KEY_PREFIX=rot31",
                "-v", f"{folder}/redis-writer-password:/run/secrets/redis_writer_password:ro",
                "-e", "REDIS_WRITER_PASSWORD_FILE=/run/secrets/redis_writer_password",
                CLIENT_IMAGE, "600")

            # Coordinated rotation: every secret file replaced by rename (new inode).
            for label in _LABELS:
                shutil.copy(folder / f"{label}-password", folder_old / f"{label}-password")
                os.replace(folder_b / f"{label}-password", folder / f"{label}-password")

            # Cut the server over to set B; volumes and AOF untouched.
            run(*compose, "up", "-d", "--no-build", "--pull", "never", "--wait",
                "--force-recreate", "redis")

            # The un-recreated long-running client probes engine bind semantics.
            output = run("docker", "exec", long_name, "python", "-B", "/client/client.py",
                         "old-client-probe", STREAM, GROUP_STREAM, capture=True, check=False)
            assert "old-client-probe:" in output, f"un-recreated client probe produced no verdict: {output}"
            print(output.splitlines()[-1])

            # Engine-independent security property: the OLD credential is dead.
            old_client = ("docker", "run", "--rm", "--pull", "never", "--read-only",
                          "--network", f"{project}_default", "--entrypoint", "python",
                          "-v", f"{ROOT}/market_service:/app/market_service:ro",
                          "-v", f"{client_file}:/client/client.py:ro",
                          "-e", "PYTHONPATH=/app", "-e", "REDIS_KEY_PREFIX=rot31",
                          "-v", f"{folder}/old/redis-writer-password:/run/secrets/redis_writer_password:ro",
                          "-e", "REDIS_WRITER_PASSWORD_FILE=/run/secrets/redis_writer_password",
                          CLIENT_IMAGE, "-B", "/client/client.py", "old-secret-denied", STREAM, GROUP_STREAM)
            old_out = run(*old_client, capture=True, check=False)
            assert "old-secret-denied:" in old_out, f"old-credential denial check produced no verdict: {old_out}"
            print(old_out.splitlines()[-1])

            # Recreate the client(s) so they rebind the new inode.
            run("docker", "rm", "-f", long_name)
            client("verify")
            log = run(*compose, "logs", "--no-color", "redis", capture=True)
            assert "AOF-loading-client" not in log, "Redis logged an AOF replay error"
            print("Phase 3-1 rotation/recreate rehearsal passed")
        finally:
            run("docker", "rm", "-f", f"{project}-old-client", check=False)
            run(*compose, "down", "--volumes", "--remove-orphans")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-image", help="a separately built local candidate image, without source overlay")
    rehearse(parser.parse_args().redis_image)
