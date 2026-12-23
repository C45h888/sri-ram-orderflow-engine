"""Build the server's fail-closed ACL and connect local maintenance by role."""

from __future__ import annotations

import hashlib
import json
import os
import re
import socket
import sys
from pathlib import Path


SOCKET_PATH = "/tmp/redis.sock"
INTERPRET_MANIFEST = Path(__file__).with_name("interpret_namespaces.json")
PASSWORD_FILES = {
    "market_writer": "REDIS_WRITER_PASSWORD_FILE",
    "interpret": "REDIS_READER_PASSWORD_FILE",
    "redis_health": "REDIS_HEALTH_PASSWORD_FILE",
    "redis_hygiene": "REDIS_HYGIENE_PASSWORD_FILE",
    "redis_prune": "REDIS_PRUNE_PASSWORD_FILE",
    "scenario_reader": "REDIS_SCENARIO_READER_PASSWORD_FILE",
}
WRITER_COMMANDS = (
    "ping", "get", "set", "setex", "exists", "del", "unlink", "ttl", "scan",
    "xadd", "xtrim", "xlen", "xrange", "xrevrange", "xread", "xreadgroup",
    "xgroup|create", "xinfo|groups", "script|load", "eval", "evalsha", "config|get",
)
PRUNE_EVIDENCE_FAMILIES = ("stream:raw:", "stream:microstructure:")
PRUNE_CALC_FAMILIES = ("stream:substrate:", "stream:domain:", "stream:collated:")
SCENARIO_NAMESPACES = ("micro.status", "micro.events", "micro.status.events")
RANGE_COMMANDS = ("xrange", "xrevrange")
VENUES = ("futures", "spot")
MAX_SYMBOL_LENGTH = 32


class PolicyError(ValueError):
    """An ACL/setup error whose message is safe for startup logs."""


def key_prefix() -> str:
    prefix = os.environ.get("REDIS_KEY_PREFIX", "marketflow").strip(":")
    if not re.fullmatch(r"[A-Za-z0-9_.:-]+", prefix):
        raise PolicyError("REDIS_KEY_PREFIX must be a nonempty literal key prefix")
    return prefix


def read_password(role: str) -> bytes:
    env_name = PASSWORD_FILES[role]
    path = os.environ.get(env_name)
    if not path:
        raise PolicyError(f"{env_name} is required")
    try:
        file = Path(path)
        if not file.is_file():
            raise OSError
        with file.open("rb") as source:
            password = source.read(1027)
    except (OSError, ValueError):
        raise PolicyError(f"{env_name} must name a readable password file") from None
    if password.endswith(b"\r\n"):
        password = password[:-2]
    elif password.endswith(b"\n"):
        password = password[:-1]
    if not re.fullmatch(rb"[A-Za-z0-9_-]{32,1024}", password):
        raise PolicyError(f"{env_name} must contain a URL-safe secret of 32 to 1024 bytes")
    return password


def _unique_passwords() -> dict[str, str]:
    hashes: dict[str, str] = {}
    for role, env_name in PASSWORD_FILES.items():
        if role == "scenario_reader" and not os.environ.get(env_name):
            continue
        digest = hashlib.sha256(read_password(role)).hexdigest()
        if digest in hashes.values():
            raise PolicyError("Redis password files must contain distinct credentials")
        hashes[role] = digest
    return hashes


def _manifest() -> dict[str, dict[str, str]]:
    try:
        manifest = json.loads(INTERPRET_MANIFEST.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise PolicyError("cannot read the packaged interpretation namespace manifest") from None
    if not isinstance(manifest, dict) or not all(ns in manifest for ns in SCENARIO_NAMESPACES):
        raise PolicyError("incomplete interpretation namespace manifest")
    for spec in manifest.values():
        if not isinstance(spec, dict) or set(spec) != {"kind", "template"}:
            raise PolicyError("invalid interpretation namespace record")
        kind, template = spec["kind"], spec["template"]
        if (
            kind not in ("latest", "stream")
            or not isinstance(template, str)
            or not template.startswith(kind + ":")
            or not all(
                part in ("{symbol}", "{venue}") or re.fullmatch(r"[A-Za-z0-9_.-]+", part)
                for part in template.split(":")
            )
        ):
            raise PolicyError("invalid interpretation namespace kind or key template")
    return manifest


def _scenario_scope() -> tuple[str, str]:
    raw_symbol = os.environ.get("SCENARIO_CAPTURE_SYMBOL", "").strip()
    if not re.fullmatch(rf"[A-Za-z0-9]{{1,{MAX_SYMBOL_LENGTH}}}", raw_symbol):
        raise PolicyError("SCENARIO_CAPTURE_SYMBOL must be an explicit alphanumeric symbol")
    venue = os.environ.get("SCENARIO_CAPTURE_VENUE", "").strip().lower()
    if venue in {"perp", "perps", "usdm"}:
        venue = "futures"
    if venue not in VENUES:
        raise PolicyError("SCENARIO_CAPTURE_VENUE must explicitly select futures or spot")
    return raw_symbol.upper(), venue


def _commands(names: tuple[str, ...]) -> str:
    return " ".join(f"+{name}" for name in names)


def _selector(names: tuple[str, ...], keys: list[str]) -> str:
    if not keys:
        raise PolicyError("missing keys for a reader ACL selector")
    return f"({_commands(names)} " + " ".join(f"%R~{key}" for key in keys) + ")"


def _reader_selectors(
    prefix: str, manifest: dict[str, dict[str, str]], *, scenario: bool,
) -> str:
    keys: dict[str, list[str]] = {"latest": [], "stream": []}
    if scenario:
        symbol, venue = _scenario_scope()
        for ns, kind in zip(SCENARIO_NAMESPACES, ("latest", "stream", "stream"), strict=True):
            spec = manifest[ns]
            template = spec["template"]
            if spec["kind"] != kind or not {"{venue}", "{symbol}"}.issubset(template.split(":")):
                raise PolicyError("invalid scenario reader scope template")
            keys[kind].append(prefix + ":" + template.format(symbol=symbol, venue=venue))
    else:
        for spec in sorted(manifest.values(), key=lambda record: record["template"]):
            template = spec["template"]
            # Redis globs have no bounded-repeat operator and '*' can match a
            # colon. Enumerating only symbol lengths keeps each slot isolated.
            symbols = (
                ["[A-Z0-9]" * n for n in range(1, MAX_SYMBOL_LENGTH + 1)]
                if "{symbol}" in template else [""]
            )
            venues = VENUES if "{venue}" in template else ("",)
            keys[spec["kind"]].extend(
                prefix + ":" + template.format(symbol=symbol, venue=venue)
                for venue in venues for symbol in symbols
            )
    return " ".join((
        _selector(("get",), keys["latest"]),
        _selector(RANGE_COMMANDS if scenario else (*RANGE_COMMANDS, "xlen"), keys["stream"]),
    ))


def generate_acl(path: Path) -> None:
    prefix = key_prefix()
    hashes = _unique_passwords()
    manifest = _manifest()
    trim_keys = " ".join(
        f"~{prefix}:{family}*" for family in (*PRUNE_EVIDENCE_FAMILIES, *PRUNE_CALC_FAMILIES)
    )
    rules = {
        "market_writer": f"~{prefix}:* {_commands(WRITER_COMMANDS)}",
        "interpret": "+ping " + _reader_selectors(prefix, manifest, scenario=False),
        "redis_health": "+ping",
        # Redis matches the first INFO argument for these rules. SCAN has
        # no key arguments, so ACLs cannot enforce its MATCH pattern.
        "redis_hygiene": "+info|persistence +dbsize",
        "redis_prune": f"+info|persistence +scan +xlen +xrange +xdel {trim_keys}",
    }
    if "scenario_reader" in hashes:
        rules["scenario_reader"] = _reader_selectors(prefix, manifest, scenario=True)
    try:
        with open(path, "x", encoding="ascii", opener=_private_opener) as acl:
            # Redis 7.4 uses the default ACL when its internal AOF loader
            # rechecks queued commands at EXEC. Keep that internal replay
            # working without making the identity usable by ANY connection:
            # reset removes nopass and all passwords; off disables AUTH.
            acl.write("user default reset off +@all ~* &*\n")
            for role, digest in hashes.items():
                acl.write(f"user {role} reset on #{digest} {rules[role]}\n")
    except OSError:
        raise PolicyError("cannot write the private Redis ACL file") from None


def _private_opener(path: str, flags: int) -> int:
    return os.open(path, flags, 0o600)


def maintenance_client(role: str):
    import redis  # The image supplies redis-py for the maintenance workers.

    return redis.Redis(
        unix_socket_path=SOCKET_PATH,
        username=role,
        password=read_password(role),
        decode_responses=True,
    )


def _send_command(conn: socket.socket, reply, *args: bytes) -> bytes:
    # RESP bulk strings preserve the password bytes, without shell or URL auth.
    conn.sendall(
        b"*%d\r\n" % len(args)
        + b"".join(b"$%d\r\n%s\r\n" % (len(arg), arg) for arg in args)
    )
    return reply.readline(512)


def healthy() -> bool:
    password = read_password("redis_health")
    try:
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            conn.connect(SOCKET_PATH)
            with conn.makefile("rb") as reply:
                if _send_command(conn, reply, b"AUTH", b"redis_health", password) != b"+OK\r\n":
                    return False
                if _send_command(conn, reply, b"PING") != b"+PONG\r\n":
                    return False
        with socket.socket(socket.AF_UNIX) as conn:
            conn.settimeout(1)
            conn.connect(SOCKET_PATH)
            with conn.makefile("rb") as reply:
                return _send_command(conn, reply, b"PING").startswith(b"-NOAUTH ")
    except OSError:
        return False


def main(args: list[str]) -> int:
    try:
        if args == ["healthcheck"]:
            return 0 if healthy() else 1
        if len(args) == 2 and args[0] == "generate-acl":
            generate_acl(Path(args[1]))
            return 0
    except PolicyError as exc:
        print(f"redis_access: {exc}", file=sys.stderr)
        return 1
    print("usage: redis_access.py {generate-acl OUTPUT|healthcheck}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
