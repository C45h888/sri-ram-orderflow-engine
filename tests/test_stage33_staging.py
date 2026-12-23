"""Phase 3-3 disposable staging preparation and topology preflight tests."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "hermes_phase33_staging.py"


def _load():
    spec = importlib.util.spec_from_file_location("hermes_phase33_staging", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


STAGE = _load()
HERMES_BASE = "nousresearch/hermes-agent@sha256:" + "a" * 64


def _env(project="hermes-stage33-test"):
    return {
        "COMPOSE_PROJECT_NAME": project,
        "RUNTIME_ENV_FILE": "/tmp/hermes-stage33/staging.env",
        "HERMES_IMAGE": HERMES_BASE,
        "MARKET_SCENARIO_ENABLED": "false",
    }


def _config(project="hermes-stage33-test"):
    return {
        "name": project,
        "networks": {
            "default": {},
            "toolplane": {"internal": True},
            "store-reader": {"internal": True},
            "computeplane": {"internal": True},
            "egress": {"internal": False},
        },
        "services": {
            "redis": {"networks": {"default": {}, "store-reader": {}}},
            "postgres": {"networks": {"default": {}, "store-reader": {}}},
            "db-init": {"networks": {"default": {}}},
            "poller": {"networks": {"default": {}}},
            "calculation": {"networks": {"default": {}, "toolplane": {}}},
            "analysis": {"networks": {"default": {}}},
            "ooagent": {"networks": {"default": {}}},
            "scenario-db-init": {"secrets": ["pg_scenario_password"]},
            "hermes-compute": {"networks": {"computeplane": {}}},
            "market-scenarios": {
                "user": "marketflow",
                "read_only": True,
                "cap_drop": ["ALL"],
                "networks": {"toolplane": {}, "store-reader": {}},
                "secrets": [
                    {"source": "redis_scenario_password"},
                    {"source": "pg_scenario_password"},
                ],
                "environment": {
                    "SCENARIO_REDIS_URL": (
                        "redis://scenario_reader@redis-scenario-store:6379/0"
                    ),
                    "SCENARIO_DATABASE_URL": (
                        "postgresql://scenario_ro@postgres-scenario-store:5432/marketflow"
                    ),
                },
            },
            "hermes": {
                "build": {"args": {"HERMES_IMAGE": HERMES_BASE}},
                "networks": {"toolplane": {}, "egress": {}, "computeplane": {}},
                "environment": {
                    "MARKET_SCENARIO_URL": "http://market-scenarios:8070",
                    "MARKET_SCENARIO_ENABLED": "false",
                },
            },
        },
    }


class PrepareTests(unittest.TestCase):
    def test_prepare_writes_disposable_env_and_synthetic_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "stage33"
            result = STAGE.prepare_staging(
                out,
                project="hermes-stage33-test",
                hermes_image=HERMES_BASE,
                scenario_service_enabled=True,
                market_scenario_enabled=False,
            )
            self.assertEqual(result["status"], "prepared")
            env_text = (out / "staging.env").read_text(encoding="utf-8")
            self.assertIn("RUNTIME_ENV_FILE=", env_text)
            self.assertIn("STAGE33_COMPOSE_OVERRIDE=", env_text)
            wrapper = (out / "stage33.sh").read_text(encoding="utf-8")
            self.assertIn("hermes_phase33_staging.py", wrapper)
            self.assertIn("compose --env-file", wrapper)
            self.assertTrue((out / "stage33.sh").stat().st_mode & 0o111)
            self.assertIn("SCENARIO_SERVICE_ENABLED=true", env_text)
            self.assertIn("MARKET_SCENARIO_ENABLED=false", env_text)
            self.assertIn("OPENROUTER_API_KEY=\n", env_text)
            self.assertIn("TELEGRAM_BOT_TOKEN=\n", env_text)
            self.assertNotIn("NOOA_API_KEY=legacy", env_text)
            self.assertEqual((out / "staging.env").stat().st_mode & 0o777, 0o600)
            secrets = sorted((out / "secrets").iterdir())
            self.assertEqual(len(secrets), 7)
            self.assertTrue(all(p.stat().st_size >= 64 for p in secrets))
            self.assertTrue(
                all(p.stat().st_mode & 0o777 == 0o444 for p in secrets)
            )
            env = STAGE.read_env_file(out / "staging.env")
            ports = [
                int(env["REDIS_HOST_PORT"]),
                int(env["POSTGRES_HOST_PORT"]),
                int(env["CALC_CONTROL_HOST_PORT"]),
                int(env["ANALYSIS_CONTROL_HOST_PORT"]),
            ]
            self.assertEqual(len(set(ports)), 4)
            self.assertNotIn(6379, ports)
            self.assertNotIn(5433, ports)
            self.assertNotIn(8041, ports)
            self.assertNotIn(8042, ports)
            override_text = (out / "images.override.yml").read_text()
            override = json.loads(override_text.split("\n", 1)[1])
            self.assertEqual(
                set(override["services"]),
                {
                    "redis", "db-init", "scenario-db-init", "poller",
                    "calculation", "analysis", "ooagent", "market-scenarios",
                    "hermes", "hermes-compute",
                },
            )
            self.assertTrue(all(
                spec["image"].endswith(":hermes-stage33-test")
                for spec in override["services"].values()
            ))
            self.assertEqual(result["secret_sha256"].keys(), {
                "redis-writer-password",
                "redis-probe-password",
                "redis-health-password",
                "redis-hygiene-password",
                "redis-prune-password",
                "redis-scenario-password",
                "postgres-scenario-password",
            })

    def test_prepare_requires_a_digest_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "pinned by"):
                STAGE.prepare_staging(
                    Path(tmp) / "stage33",
                    project="hermes-stage33-test",
                    hermes_image="nousresearch/hermes-agent:latest",
                )

    def test_prepare_refuses_to_overwrite_an_existing_staging_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "stage33"
            STAGE.prepare_staging(
                out, project="hermes-stage33-test", hermes_image=HERMES_BASE,
            )
            with self.assertRaisesRegex(ValueError, "non-empty"):
                STAGE.prepare_staging(
                    out, project="hermes-stage33-test", hermes_image=HERMES_BASE,
                )


class TopologyTests(unittest.TestCase):
    def test_valid_fixture_passes(self):
        self.assertEqual(STAGE.validate_topology(_config(), _env()), [])

    def test_repo_compose_never_mounts_production_env_directly(self):
        self.assertEqual(STAGE.validate_compose_source(ROOT), [])
        text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertNotRegex(text, r"^\s*-\s*path:\s*\.env\s*$")
        self.assertIn("${RUNTIME_ENV_FILE:-.env}", text)
        self.assertIn("HERMES_MINIMAX_API_KEY:-${NOOA_API_KEY:-}", text)
        self.assertIn("${REDIS_HOST_PORT:-6379}", text)
        self.assertIn("${POSTGRES_HOST_PORT:-5433}", text)

    def test_pinned_images_keep_artifact_labels_and_helper_permissions(self):
        hermes = (ROOT / "hermes" / "Dockerfile").read_text(encoding="utf-8")
        self.assertGreaterEqual(hermes.count("ARG HERMES_IMAGE"), 2)
        self.assertIn('crypto-ai-anal.base-image="${HERMES_IMAGE}"', hermes)
        redis = (ROOT / "docker-redis" / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("chmod 0644", redis)
        self.assertIn("/usr/local/bin/redis_access.py", redis)

    def test_scenario_service_cannot_publish_or_join_default(self):
        config = _config()
        config["services"]["market-scenarios"]["ports"] = [{"published": "8070"}]
        config["services"]["market-scenarios"]["networks"]["default"] = {}
        failures = STAGE.validate_topology(config, _env())
        self.assertTrue(any("no host port" in item for item in failures))
        self.assertTrue(any("only toolplane and store-reader" in item for item in failures))

    def test_scenario_service_cannot_receive_writer_or_unscoped_env(self):
        config = _config()
        config["services"]["market-scenarios"]["environment"].update({
            "REDIS_URL": "redis://market_writer@redis:6379/0",
            "DATABASE_URL": "postgresql://marketflow@postgres/marketflow",
        })
        failures = STAGE.validate_topology(config, _env())
        self.assertTrue(any("REDIS_URL" in item for item in failures))
        self.assertTrue(any("DATABASE_URL" in item for item in failures))
        self.assertTrue(any("market_writer" in item for item in failures))

    def test_hermes_cannot_receive_store_access(self):
        config = _config()
        config["services"]["hermes"]["environment"]["DATABASE_URL"] = (
            "postgresql://marketflow@postgres/marketflow"
        )
        config["services"]["hermes"]["networks"]["store-reader"] = {}
        failures = STAGE.validate_topology(config, _env())
        self.assertTrue(any("store setting DATABASE_URL" in item for item in failures))
        self.assertTrue(any("Hermes must join only" in item for item in failures))

    def test_internal_network_and_pin_invariants_are_enforced(self):
        config = _config()
        config["networks"]["store-reader"]["internal"] = False
        config["services"]["hermes"]["build"]["args"]["HERMES_IMAGE"] = (
            "nousresearch/hermes-agent:latest"
        )
        failures = STAGE.validate_topology(config, _env())
        self.assertTrue(any("store-reader network must be internal" in item for item in failures))
        self.assertTrue(any("build base does not match" in item for item in failures))

    def test_preflight_record_contains_no_secret_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "stage33"
            STAGE.prepare_staging(
                directory,
                project="hermes-stage33-test",
                hermes_image=HERMES_BASE,
            )
            env_file = directory / "staging.env"
            record = directory / "record.json"
            with patch.object(STAGE, "render_config", return_value=_config()):
                result = STAGE.preflight(env_file, "hermes-stage33-test", record)
            self.assertEqual(result["status"], "preflight_pass")
            written = record.read_text(encoding="utf-8")
            parsed = json.loads(written)
            self.assertEqual(parsed["project"], "hermes-stage33-test")
            env = STAGE.read_env_file(env_file)
            # The record must never persist synthetic passwords or secret hashes.
            for key in ("POSTGRES_PASSWORD", "PG_READER_PASSWORD"):
                self.assertNotIn(env[key], written)
            self.assertNotIn("secret_sha256", parsed)


if __name__ == "__main__":
    unittest.main()
