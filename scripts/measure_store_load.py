#!/usr/bin/env python3
"""Sample store load for the Phase 3-4 release matrix (read-only).

Collects, per sample:
- Redis: used/maxmemory, policy, persistence state, key counts per logical DB,
  via the container-local Unix socket under the `redis_hygiene` maintenance
  identity (observe-only; no writer or probe credential is used or needed).
- Postgres: per-table live/dead row estimates and database size, via `psql`
  SELECTs on statistics views inside the postgres container.
- Engine view: `docker stats` memory/CPU for both containers.

No credentials are read on the host; everything runs inside the containers.
Single-shot by default; `--interval/--duration` produces a series.

Usage:
  python3 scripts/measure_store_load.py --redis-container <name> \
      --postgres-container <name> [--out file.json] [--interval 30 --duration 300]
"""

from __future__ import annotations

import argparse
import json
import subprocess
import time

REDIS_PROBE = r"""
import json, os, socket
from pathlib import Path

import os as _os
from pathlib import Path as _Path

secret = _os.environ.get("REDIS_HYGIENE_PASSWORD_FILE", "")
password = _Path(secret).read_text().strip() if secret and _Path(secret).is_file() else None

sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
sock.connect("/tmp/redis.sock")
sock.settimeout(3)

def command(*parts):
    payload = ("*" + str(len(parts)) + "\r\n").encode()
    for part in parts:
        data = part.encode()
        payload += b"$" + str(len(data)).encode() + b"\r\n" + data + b"\r\n"
    sock.sendall(payload)
    buffer = b""
    while b"\r\n" not in buffer:
        buffer += sock.recv(65536)
    line, _, rest = buffer.partition(b"\r\n")
    if line.startswith(b"+") or line.startswith(b":"):
        return (line[1:] or rest).decode()
    if line.startswith(b"$"):
        length = int(line[1:])
        while len(rest) < length + 2:
            rest += sock.recv(65536)
        return rest[:length].decode()
    return line.decode()

authed = command("AUTH", "redis_hygiene", password) if password else "anonymous (pre-auth store)"
info = command("INFO", "memory")
keyspace = command("INFO", "keyspace")
persistence = command("INFO", "persistence")
stats = command("INFO", "stats")
result = {"auth": authed, "info_memory": info, "info_keyspace": keyspace,
          "info_persistence": persistence, "info_stats": stats}
print(json.dumps(result))
sock.close()
"""


def _parse_info(payload: str) -> dict[str, str]:
    result = {}
    for line in payload.splitlines():
        if line and not line.startswith("#") and ":" in line:
            key, _, value = line.partition(":")
            result[key] = value
    return result


def _run(args: list[str], timeout: float = 15.0) -> str:
    completed = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    if completed.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:3])}... failed: {completed.stderr.strip()[:300]}")
    return completed.stdout.strip()


def docker_stats(container: str) -> dict[str, str]:
    out = _run(["docker", "stats", "--no-stream", "--format",
                "{{json .}}", container])
    payload = json.loads(out.splitlines()[-1])
    return {"mem_used": payload.get("MemUsage", ""), "cpu": payload.get("CPUPerc", ""),
            "mem_pct": payload.get("MemPerc", "")}


def redis_sample(container: str) -> dict:
    exec_args = ["docker", "exec", "-i", "-e",
                 "REDIS_HYGIENE_PASSWORD_FILE=/run/secrets/redis_hygiene_password",
                 container, "python3", "-B", "-"]
    completed = subprocess.run(exec_args, input=REDIS_PROBE, capture_output=True,
                               text=True, timeout=25.0)
    if completed.returncode != 0:
        raise RuntimeError(f"redis probe failed: {completed.stderr.strip()[:300]}")
    payload = json.loads(completed.stdout.strip().splitlines()[-1])
    memory = _parse_info(payload["info_memory"])
    keyspace = _parse_info(payload["info_keyspace"])
    persistence = _parse_info(payload["info_persistence"])
    stats = _parse_info(payload.get("info_stats", ""))
    return {
        "auth": payload["auth"],
        "used_memory_human": memory.get("used_memory_human"),
        "used_memory_dataset_pct": memory.get("used_memory_dataset_perc"),
        "maxmemory_human": memory.get("maxmemory_human"),
        "maxmemory_policy": memory.get("maxmemory_policy"),
        "fragmentation_ratio": memory.get("mem_fragmentation_ratio"),
        "keys_by_db": {key: value for key, value in keyspace.items() if key.startswith("db")},
        "aof_enabled": persistence.get("aof_enabled"),
        "aof_last_write_status": persistence.get("aof_last_write_status"),
        "rdb_last_bgsave_status": persistence.get("rdb_last_bgsave_status"),
        "used_memory_peak_human": memory.get("used_memory_peak_human"),
        "evicted_keys": stats.get("evicted_keys"),
        "expired_keys": stats.get("expired_keys"),
        "total_commands_processed": stats.get("total_commands_processed"),
    }


def postgres_sample(container: str, user: str, database: str) -> dict:
    counts = _run(["docker", "exec", container, "psql", "-U", user, "-d", database, "-tAc",
                   "SELECT relname, n_live_tup, n_dead_tup FROM pg_stat_user_tables "
                   "ORDER BY n_live_tup DESC LIMIT 12"])
    size = _run(["docker", "exec", container, "psql", "-U", user, "-d", database, "-tAc",
                 "SELECT pg_size_pretty(pg_database_size(current_database()))"])
    tables = {}
    for line in counts.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) == 3:
            tables[parts[0]] = {"live_rows": int(parts[1]), "dead_rows": int(parts[2])}
    return {"db_size_pretty": size, "tables": tables}


def one_sample(args) -> dict:
    sample: dict = {"utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    if args.redis_container:
        sample["redis"] = redis_sample(args.redis_container)
        sample["redis_engine"] = docker_stats(args.redis_container)
    if args.postgres_container:
        sample["postgres"] = postgres_sample(args.postgres_container, args.pg_user, args.pg_db)
        sample["postgres_engine"] = docker_stats(args.postgres_container)
    return sample


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--redis-container", default="harness-crypto-analysis-redis-1")
    parser.add_argument("--postgres-container", default="harness-crypto-analysis-postgres-1")
    parser.add_argument("--pg-user", default="marketflow")
    parser.add_argument("--pg-db", default="marketflow")
    parser.add_argument("--interval", type=int, default=0, help="seconds between samples (0 = single shot)")
    parser.add_argument("--duration", type=int, default=0, help="total sampling window in seconds")
    parser.add_argument("--out")
    args = parser.parse_args()

    samples = []
    if args.interval and args.duration:
        started = time.monotonic()
        while time.monotonic() - started < args.duration:
            samples.append(one_sample(args))
            time.sleep(args.interval)
    else:
        samples.append(one_sample(args))

    payload = {"samples": samples, "count": len(samples)}
    print(json.dumps(payload, indent=2))
    if args.out:
        with open(args.out, "w", encoding="utf-8") as out:
            json.dump(payload, out, indent=2)
            out.write("\n")


if __name__ == "__main__":
    main()
