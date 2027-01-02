"""Identity plane — one Scope authority (symbol + venue) for the whole runtime.

These tests pin the alignment that replaced nine symbol authorities and a
literal ``"spot"`` venue default:

* the runtime trades SOLUSDT on **futures** (capture is futures-primary);
* every CLI default is DERIVED from Settings, never a literal;
* ``market.read`` reads live venue-scoped Redis projections, not the frozen
  collated plane, and never returns a number without an age.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import unittest
from contextlib import contextmanager

from market_service.runtime.scope import (
    CANONICAL_VENUE,
    DEFAULT_SYMBOL,
    VENUES,
    Scope,
    normalize_symbol,
    normalize_venue,
    resolve_scope,
)


@contextmanager
def _runtime_env(**env: str):
    """Scoped env with a placeholder DATABASE_URL the refusal path never uses."""
    keys = ("SYMBOLS", "POLL_SYMBOLS", "MICROSTRUCTURE_SYMBOL",
            "MICROSTRUCTURE_VENUE", "DATABASE_URL", "REDIS_URL")
    old = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)
        os.environ["DATABASE_URL"] = "postgresql://test:test@127.0.0.1:1/test"
        os.environ.update({k: v for k, v in env.items() if v is not None})
        yield
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def _settings(**env: str):
    """Build a Settings with a scoped environment (never the real .env)."""
    keys = ("SYMBOLS", "POLL_SYMBOLS", "MICROSTRUCTURE_VENUE", "DATABASE_URL")
    old = {k: os.environ.get(k) for k in keys}
    try:
        for k in keys:
            os.environ.pop(k, None)
        os.environ.update(env)
        from market_service.config import Settings
        return Settings.from_redis_env()
    finally:
        for k, v in old.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class VenueVocabularyTests(unittest.TestCase):
    def test_canonical_venue_is_futures(self):
        # capture.py: "Primary venue is now futures (SOL-USDT perps) — spot is
        # legacy." The engine default must match what capture writes.
        self.assertEqual(CANONICAL_VENUE, "futures")

    def test_perps_normalises_to_futures(self):
        self.assertEqual(normalize_venue("perps"), "futures")
        self.assertEqual(normalize_venue("PERPS"), "futures")
        self.assertEqual(normalize_venue(" futures "), "futures")

    def test_spot_is_still_expressible(self):
        self.assertEqual(normalize_venue("spot"), "spot")
        self.assertIn("spot", VENUES)

    def test_unknown_venue_raises(self):
        with self.assertRaises(ValueError):
            normalize_venue("ftures")          # typo must not resolve
        with self.assertRaises(ValueError):
            normalize_venue("")

    def test_scope_normalises_on_construction(self):
        self.assertEqual(Scope("solusdt", "perps").venue, "futures")
        self.assertEqual(Scope("solusdt", "perps").symbol, "SOLUSDT")
        self.assertEqual(normalize_symbol(" solusdt "), "SOLUSDT")


class SettingsIdentityTests(unittest.TestCase):
    def test_default_identity_is_sol_futures(self):
        s = _settings()
        self.assertEqual(s.symbols, ("SOLUSDT",))
        self.assertEqual(s.venue, "futures")
        self.assertEqual(Scope.from_settings(s).symbol, "SOLUSDT")
        self.assertEqual(Scope.from_settings(s).venue, "futures")

    def test_microstructure_venue_env_is_honoured(self):
        # The SAME env var the capture container reads — the engine cannot
        # disagree with capture.
        self.assertEqual(_settings(MICROSTRUCTURE_VENUE="spot").venue, "spot")
        self.assertEqual(_settings(MICROSTRUCTURE_VENUE="perps").venue, "futures")

    def test_unknown_venue_env_fails_at_construction(self):
        with self.assertRaises(ValueError):
            _settings(MICROSTRUCTURE_VENUE="nonsense")

    def test_scope_resolution_reports_sources(self):
        payload = resolve_scope(_settings()).to_dict()
        self.assertEqual(payload["symbol"], DEFAULT_SYMBOL)
        self.assertEqual(payload["venue"], "futures")
        self.assertIn("symbol", payload["sources"])


class CliDefaultsAreDerivedTests(unittest.TestCase):
    """A literal symbol/venue default is the bug this plane exists to prevent."""

    def test_no_literal_identity_defaults_in_the_cli(self):
        src = pathlib.Path(
            "market_service/commands/poller_control.py").read_text()
        literals = re.findall(
            r'default="(?:[A-Z]+USDT|spot|futures|perps)"', src)
        self.assertEqual(literals, [],
                         f"CLI re-declares identity: {literals}")

    def test_cli_scope_command_reports_the_runtime_identity(self):
        import io
        from contextlib import redirect_stdout
        from unittest.mock import patch

        from market_service.commands import poller_control
        from market_service.runtime.redis_store import Redis

        class _EmptyRedis:
            async def get(self, key):
                return None

            async def aclose(self):
                return None

        with _runtime_env(
            SYMBOLS="SOLUSDT",
            REDIS_URL="redis://market_writer:fixture@127.0.0.1:1/0",
        ), patch.object(Redis, "from_url", return_value=_EmptyRedis()):
            with redirect_stdout(io.StringIO()) as stdout:
                code = poller_control.main(["scope"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["rest_poller"]["configured"]["symbols"],
                         ["SOLUSDT"])
        self.assertEqual(payload["rest_poller"]["configured"]["source"],
                         "symbols_env")
        self.assertEqual(payload["ws_capture"]["configured"],
                         {"symbol": DEFAULT_SYMBOL, "venue": "futures"})


if __name__ == "__main__":
    unittest.main()
