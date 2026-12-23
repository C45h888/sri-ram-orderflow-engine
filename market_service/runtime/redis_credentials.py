"""Bind deployed Redis identities to their own mounted credential files.

Passwords are passed to redis-py separately from the URL: service settings,
diagnostics and the Compose model can carry the endpoint without the secret.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urlsplit


WRITER_ROLE = "market_writer"
PROBE_ROLE = "interpret"
SCENARIO_ROLE = "scenario_reader"
_CREDENTIAL_FILES = {
    WRITER_ROLE: "REDIS_WRITER_PASSWORD_FILE",
    PROBE_ROLE: "REDIS_READER_PASSWORD_FILE",
    SCENARIO_ROLE: "REDIS_SCENARIO_READER_PASSWORD_FILE",
}
_FILE_PASSWORD = re.compile(rb"[A-Za-z0-9_-]{32,1024}\Z")


def _password_file(path: str, *, variable: str) -> str:
    try:
        file = Path(path)
        if not file.is_file():
            raise OSError
        with file.open("rb") as source:
            secret = source.read(1027)
    except (OSError, ValueError):
        raise ValueError(f"cannot read the Redis credential file named by {variable}") from None
    if secret.endswith(b"\r\n"):
        secret = secret[:-2]
    else:
        secret = secret.removesuffix(b"\n")
    if _FILE_PASSWORD.fullmatch(secret) is None:
        raise ValueError(f"invalid Redis credential in {variable}")
    return secret.decode("ascii")


def redis_password_options(
    url: str, *, reader: bool = False, scenario_reader: bool = False,
) -> dict[str, str]:
    """Keep probe and writer credential selection separate, including on the host.

    An explicitly authenticated URL remains usable by operator and fixture
    clients. The deployed Compose services use only file-based passwords.
    """
    if reader and scenario_reader:
        raise ValueError("select either the probe or scenario Redis identity, not both")
    role = SCENARIO_ROLE if scenario_reader else (PROBE_ROLE if reader else WRITER_ROLE)
    variable = _CREDENTIAL_FILES[role]
    path = os.environ.get(variable, "").strip()
    parsed = urlsplit(url)
    supplied_user = unquote(parsed.username or "")
    if not (reader or scenario_reader or path or supplied_user == role):
        # Generic unconfigured clients may still talk to a test store. The
        # deployed Redis disables the default user regardless of client code.
        return {}
    if parsed.scheme not in ("redis", "rediss") or supplied_user != role:
        raise ValueError(f"Redis endpoint must select the {role} user")
    # redis-py gives URL query options precedence over connection kwargs.
    if any(name in {"username", "password", "credential_provider"}
           for name, _ in parse_qsl(parsed.query, keep_blank_values=True)):
        raise ValueError("Redis endpoint cannot override authentication in the query string")
    if path:
        if parsed.password is not None:
            raise ValueError(f"use {variable} or an authenticated Redis URL, not both")
        return {"password": _password_file(path, variable=variable)}
    if not parsed.password:
        raise ValueError(f"{variable} must be set for a passwordless {role} URL")
    return {}
