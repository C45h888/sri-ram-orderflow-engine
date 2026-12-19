#!/usr/bin/env python3
"""Render the Hermes profile into HERMES_HOME (/opt/data).

Idempotent, stdlib-only, no dependencies on the Hermes venv. Runs from the
container entrypoint before upstream's dispatcher, so it applies to both
`docker compose up` (PID 1 → /init → s6) and `docker compose run` (the
non-PID-1 fallback, which skips the cont-init tree entirely).

What it renders:
  config.yaml.tmpl  -> $HERMES_HOME/config.yaml            (every boot, so the
                                                           repo stays the
                                                           source of truth)
  SOUL.md           -> $HERMES_HOME/SOUL.md                (identity slot)
  HERMES.md         -> $HERMES_HOME/workspace/HERMES.md    (project context:
                                                           Hermes resolves it
                                                           from the cwd and
                                                           stops there without
                                                           a .git)
  skills/**         -> $HERMES_HOME/skills/**              (doctrine skill)
  plugins/**        -> $HERMES_HOME/plugins/**              (market read and compute clients)

Placeholders use ``${NAME}`` (required — rendering fails loudly if unset) and
``${NAME:-default}`` (optional). ``os.path.expandvars`` is deliberately not
used: it silently leaves an unset placeholder in the file, which produces a
valid-looking but wrong config.

Secrets never appear in the template. They arrive as process env
(MINIMAX_API_KEY, and later TELEGRAM_BOT_TOKEN) and Hermes reads them there.

Paths are env-derived so the renderer is testable outside the container:
  MARKET_PROFILE_DIR  default /opt/market/profile
  HERMES_HOME         default /opt/data
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def _profile() -> Path:
    return Path(os.environ.get("MARKET_PROFILE_DIR", "/opt/market/profile"))


def _home() -> Path:
    return Path(os.environ.get("HERMES_HOME", "/opt/data"))


def _plugins() -> Path:
    """The plugin tree shipped beside the profile (or an explicit override)."""
    override = os.environ.get("MARKET_PLUGINS_DIR")
    return Path(override) if override else _profile().parent / "plugins"


def substitute(text: str, *, source: str) -> str:
    """Resolve ${NAME} / ${NAME:-default}; fail loudly on an unset required one."""

    def repl(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        value = os.environ.get(name, "")
        if value:
            return value
        if default is not None:
            return default
        raise SystemExit(
            f"render: {source} requires ${name}, which is not set in the "
            f"environment. Add it to the compose service or .env."
        )

    return _VAR.sub(repl, text)


def _write(path: Path, data: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(data, encoding="utf-8")
    os.chmod(path, mode)
    print(f"render: wrote {path}", flush=True)


def _copy_tree(src: Path, dst: Path) -> None:
    for item in sorted(src.rglob("*")):
        if item.is_dir():
            continue
        if "__pycache__" in item.parts or item.suffix in {".pyc", ".pyo"}:
            continue
        target = dst / item.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(item, target)
        print(f"render: copied {item} -> {target}", flush=True)


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    for path in [root, *root.rglob("*")]:
        try:
            os.chown(path, uid, gid)
        except OSError as exc:  # pragma: no cover - only root can chown
            print(f"render: chown skipped for {path}: {exc}", flush=True)


def main() -> int:
    profile, home = _profile(), _home()
    template = profile / "config.yaml.tmpl"
    if not template.is_file():
        raise SystemExit(f"render: missing profile template at {template}")

    workspace = home / "workspace"
    home.mkdir(parents=True, exist_ok=True)
    workspace.mkdir(parents=True, exist_ok=True)

    _write(
        home / "config.yaml",
        substitute(template.read_text(encoding="utf-8"), source=str(template)),
    )

    soul = profile / "SOUL.md"
    if soul.is_file():
        _write(home / "SOUL.md", soul.read_text(encoding="utf-8"))

    runtime_map = profile / "HERMES.md"
    if runtime_map.is_file():
        # Hermes reads project context from the process cwd. The workspace is
        # the cwd, so the map must live there — a copy at the repo root would
        # be found by nothing.
        _write(workspace / "HERMES.md", runtime_map.read_text(encoding="utf-8"))

    skills = profile / "skills"
    if skills.is_dir():
        _copy_tree(skills, home / "skills")

    # HERMES_HOME persists across image rebuilds. The retired code-execution
    # tooling must not remain importable from the volume, so remove only that
    # runtime-owned directory; never sweep the workspace or operator state.
    stale_tooling = home / "tooling"
    if stale_tooling.exists() or stale_tooling.is_symlink():
        if stale_tooling.is_dir() and not stale_tooling.is_symlink():
            shutil.rmtree(stale_tooling)
        else:
            stale_tooling.unlink()
        print(f"render: removed retired tooling at {stale_tooling}", flush=True)

    plugins = _plugins()
    if plugins.is_dir():
        # Hermes discovers `$HERMES_HOME/plugins/<name>` and loads it only when
        # `plugins.enabled` names it — copied every boot so the repo wins.
        _copy_tree(plugins, home / "plugins")
    else:
        # Not fatal (a profile may legitimately ship no plugins) but loud: the
        # config above enables `market`, and a missing tree means the agent
        # silently has no data tools.
        print(f"render: WARNING no plugin tree at {plugins}", flush=True)

    if os.geteuid() == 0:
        uid = int(os.environ.get("HERMES_UID", "10000"))
        gid = int(os.environ.get("HERMES_GID", "10000"))
        _chown_tree(home, uid, gid)

    print("render: profile ready", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
