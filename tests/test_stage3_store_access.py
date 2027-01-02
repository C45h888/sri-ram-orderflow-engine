"""Source contracts for Stage 3-1; deployed permissions need real-store tests."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from market_service.commands import redis_acl_manifest
from market_service.runtime import probe
from market_service.runtime.redis_credentials import redis_password_options
from market_service.runtime.redis_store import RedisRuntimeStore

ROOT = Path(__file__).resolve().parents[1]
WRITER_URL = "redis://market_writer@redis:6379/0"
PROBE_URL = "redis://interpret@redis:6379/0"


class RedisClientIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        self.writer = "W" * 32
        self.reader = "R" * 32
        self.writer_file = folder / "redis-writer"
        self.writer_file.write_text(self.writer + "\n", encoding="ascii")
        self.reader_file = folder / "redis-probe"
        self.reader_file.write_bytes(self.reader.encode("ascii") + b"\r\n")
        env = patch.dict(os.environ, {
            "REDIS_WRITER_PASSWORD_FILE": str(self.writer_file),
            "REDIS_READER_PASSWORD_FILE": str(self.reader_file),
            "PROBE_REDIS_URL": PROBE_URL,
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_writer_and_probe_bind_to_different_files(self):
        with patch("market_service.runtime.redis_store.Redis.from_url") as connect:
            RedisRuntimeStore(WRITER_URL)
            connect.assert_called_once_with(WRITER_URL, decode_responses=True, password=self.writer)
            connect.reset_mock()
            probe.open_store()
            connect.assert_called_once_with(PROBE_URL, decode_responses=True, password=self.reader)

    def test_reader_will_not_fall_back_to_the_writer(self):
        with patch.dict(os.environ, {"PROBE_REDIS_URL": WRITER_URL}):
            with self.assertRaisesRegex(ValueError, "must select the interpret user"):
                probe.open_store()
        self.reader_file.unlink()
        with self.assertRaisesRegex(ValueError, "REDIS_READER_PASSWORD_FILE"):
            probe.open_store()

    def test_url_cannot_override_file_selected_identity(self):
        for suffix in ("?username=default", "?pass%77ord=wrong", "?credential_provider=wrong"):
            with self.subTest(suffix=suffix), self.assertRaisesRegex(ValueError, "override"):
                redis_password_options(WRITER_URL + suffix)
        with self.assertRaisesRegex(ValueError, "not both"):
            redis_password_options(WRITER_URL.replace("@", ":admin@"))

    def test_missing_or_invalid_file_never_changes_the_credential_source(self):
        self.writer_file.write_bytes(b"W" * 32 + b"\n\n")
        with self.assertRaisesRegex(ValueError, "invalid Redis credential"):
            redis_password_options(WRITER_URL)
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "REDIS_WRITER_PASSWORD_FILE"):
                redis_password_options(WRITER_URL)
            self.assertEqual(redis_password_options("redis://market_writer:fixture@redis/0"), {})
            self.assertEqual(redis_password_options("redis://interpret:fixture@redis/0", reader=True), {})


class ComposeStoreBoundaryTests(unittest.TestCase):
    def load(self, path: str) -> dict:
        return yaml.safe_load((ROOT / path).read_text(encoding="utf-8"))

    def test_interpret_acl_manifest_follows_the_canonical_probe_surface(self):
        manifest = ROOT / "docker-redis/interpret_namespaces.json"
        self.assertEqual(manifest.read_text(encoding="utf-8"), redis_acl_manifest.render())

    def test_every_shipped_redis_client_has_a_named_credential(self):
        services = self.load("docker-compose.yml")["services"]
        self.assertNotIn("ooagent", services)
        self.assertEqual({name for name, spec in services.items() if "REDIS_URL" in spec.get("environment", {})},
                         {"poller", "calculation", "analysis"})
        for service in ("poller", "calculation", "analysis"):
            spec = services[service]
            self.assertEqual(spec["environment"]["REDIS_URL"], WRITER_URL)
            self.assertIn("redis_writer_password", spec["secrets"])
            self.assertEqual(spec["environment"]["REDIS_WRITER_PASSWORD_FILE"],
                             "/run/secrets/redis_writer_password")
            self.assertEqual("redis_probe_password" in spec["secrets"], service == "calculation")
        self.assertEqual(services["calculation"]["environment"]["PROBE_REDIS_URL"], PROBE_URL)
        self.assertIn("redis_access.py", " ".join(services["redis"]["healthcheck"]["test"]))
        for service in ("hermes", "hermes-compute"):
            self.assertNotIn("secrets", services[service])
            for name in services[service].get("environment", {}):
                self.assertNotIn("REDIS", name)
                self.assertNotIn("DATABASE", name)

    def test_staging_grants_do_not_attach_network_or_enable_ingress(self):
        config = self.load("docker-compose.scenario-grants.yml")
        self.assertNotIn("networks", config)
        services = config["services"]
        self.assertEqual(set(services), {"redis", "scenario-db-init"})
        for spec in services.values():
            self.assertNotIn("env_file", spec)
            self.assertNotIn("networks", spec)
            self.assertNotIn("ports", spec)
        self.assertEqual(services["scenario-db-init"]["depends_on"], {
            "db-init": {"condition": "service_completed_successfully"},
        })

    def test_staging_network_adds_only_store_members_and_keeps_default(self):
        config = self.load("docker-compose.store-reader.yml")
        self.assertTrue(config["networks"]["store-reader"]["internal"])
        self.assertEqual(set(config["services"]), {"redis", "postgres"})
        for service, spec in config["services"].items():
            self.assertEqual(set(spec), {"networks"})
            self.assertEqual(set(spec["networks"]), {"default", "store-reader"})
            self.assertEqual(spec["networks"]["store-reader"]["aliases"], [f"{service}-scenario-store"])


if __name__ == "__main__":
    unittest.main()
