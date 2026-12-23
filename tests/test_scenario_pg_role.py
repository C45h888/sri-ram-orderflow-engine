"""Scenario reader tests. Run real PG16 tests with tests/scenario_pg_fixture.sh."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from market_service.commands import scenario_reader_role as role

FIXTURE_SOCKET = "/scenario-pg-fixture-socket"
FIXTURE_DB = "scenario_role_fixture"
OWNER_PASSWORD = "owner-fixture-only-not-secret"
LEGACY_PASSWORD = "legacy-fixture-only-not-secret"
READER_PASSWORD = "reader-fixture-'\\-only-not-secret"
NEXT_PASSWORD = "second-reader-fixture-only-not-secret"
VIEWS = (
    "microstructure_event_tape", "microstructure_capture_segment",
    "microstructure_capture_frame", "microstructure_capture_transition",
)
PRIVATE_WRITES = (
    "pg_catalog.lo_create(oid), pg_catalog.lo_creat(integer), "
    "pg_catalog.lo_from_bytea(oid, bytea), "
    "pg_catalog.pg_logical_emit_message(boolean, text, text), "
    "pg_catalog.pg_logical_emit_message(boolean, text, bytea)"
)


class ScenarioCredentialTests(unittest.TestCase):
    def test_scope_requires_both_capture_settings_and_only_accepts_pilot(self):
        self.assertEqual(role.capture_scope({role.SYMBOL_ENV: "solusdt", role.VENUE_ENV: "perps"}),
                         role.PILOT_SCOPE)
        for env in ({}, {role.SYMBOL_ENV: "SOLUSDT"},
                    {role.SYMBOL_ENV: "SOLUSDT,BTCUSDT", role.VENUE_ENV: "futures"},
                    {role.SYMBOL_ENV: "SOLUSDT", role.VENUE_ENV: "spot"},
                    {role.SYMBOL_ENV: "ETHUSDT", role.VENUE_ENV: "futures"}):
            with self.subTest(env=env), self.assertRaises(role.ConfigurationError):
                role.capture_scope(env)

    def test_password_sources_are_exclusive_and_validated_without_fallback(self):
        self.assertEqual(role.reader_password({role.PASSWORD_ENV: READER_PASSWORD}), READER_PASSWORD)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "synthetic"
            path.write_bytes(READER_PASSWORD.encode() + b"\r\n")
            self.assertEqual(role.reader_password({role.PASSWORD_FILE_ENV: str(path)}), READER_PASSWORD)
            for env in (
                {}, {"PG_READER_PASSWORD": READER_PASSWORD}, {role.PASSWORD_ENV: ""},
                {role.PASSWORD_ENV: "too-short"}, {role.PASSWORD_ENV: READER_PASSWORD + "\n"},
                {role.PASSWORD_ENV: READER_PASSWORD + "\x00"},
                {role.PASSWORD_ENV: "é" * 513}, {role.PASSWORD_FILE_ENV: "relative"},
                {role.PASSWORD_FILE_ENV: str(path.with_suffix(".missing"))},
                {role.PASSWORD_ENV: "", role.PASSWORD_FILE_ENV: str(path)},
            ):
                with self.subTest(keys=tuple(env)), self.assertRaises(role.ConfigurationError):
                    role.reader_password(env)
            path.write_bytes(READER_PASSWORD.encode() + b"\n\n")
            with self.assertRaises(role.ConfigurationError):
                role.reader_password({role.PASSWORD_FILE_ENV: str(path)})

    def test_cli_validation_never_logs_credentials_or_calls_owner_database(self):
        env = {role.SYMBOL_ENV: "SOLUSDT", role.VENUE_ENV: "futures",
               role.PASSWORD_ENV: READER_PASSWORD, role.PASSWORD_FILE_ENV: "/not-used",
               "DATABASE_URL": "synthetic-owner-url-not-secret"}
        with (patch.dict(os.environ, env, clear=True), patch.object(role, "provision") as provision,
              self.assertLogs(role.log, "ERROR") as logs):
            self.assertEqual(role.main(), 1)
        provision.assert_not_called()
        text = "\n".join(logs.output)
        self.assertIn("exactly one", text)
        self.assertNotIn(READER_PASSWORD, text)
        self.assertNotIn(env["DATABASE_URL"], text)


@unittest.skipUnless(os.environ.get("SCENARIO_PG_TEST_SOCKET_DIR") == FIXTURE_SOCKET,
                     "requires dedicated Unix-socket PG16 fixture (no network)")
class ScenarioPostgresPrivilegeTests(unittest.TestCase):
    def test_real_role_scope_read_only_and_fail_closed_drift(self):
        import asyncpg
        import psycopg
        from psycopg.conninfo import make_conninfo

        dsn = make_conninfo(host=FIXTURE_SOCKET, dbname=FIXTURE_DB, user="postgres",
                            password=OWNER_PASSWORD, connect_timeout=5)
        sql = role.SQL_PATH.read_text(encoding="utf-8")

        def provision(password=READER_PASSWORD):
            role.provision(dsn, password, role.PILOT_SCOPE, sql)

        def reader(password=READER_PASSWORD, user=role.ROLE):
            return psycopg.connect(host=FIXTURE_SOCKET, dbname=FIXTURE_DB, user=user,
                                   password=password, connect_timeout=5, autocommit=True)

        async def verify(password=READER_PASSWORD, user=role.ROLE):
            conn = await asyncpg.connect(host=FIXTURE_SOCKET, database=FIXTURE_DB,
                                         user=user, password=password, timeout=5)
            try:
                await role.verify_reader_connection(conn, role.PILOT_SCOPE)
            finally:
                await conn.close()

        with psycopg.connect(dsn, autocommit=True) as owner:
            self.assertEqual(owner.execute("SELECT current_database()").fetchone()[0], FIXTURE_DB)
            legacy_sql = Path("db/reader_role.sql").read_text(encoding="utf-8")
            owner.execute(legacy_sql.replace(":'pw'", f"'{LEGACY_PASSWORD}'").replace(':"db"', FIXTURE_DB))

            with self.assertRaisesRegex(role.BoundaryError, "PUBLIC TEMP"):
                provision()
            self.assertFalse(owner.execute("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = 'scenario_ro')").fetchone()[0])
            self.assertIsNone(owner.execute("SELECT to_regnamespace('scenario_read')").fetchone()[0])
            owner.execute(f"GRANT TEMPORARY ON DATABASE {FIXTURE_DB} TO interpret_ro")
            owner.execute(f"REVOKE TEMPORARY ON DATABASE {FIXTURE_DB} FROM PUBLIC")

            with self.assertRaisesRegex(role.BoundaryError, "PUBLIC EXECUTE"):
                provision()
            owner.execute(f"GRANT EXECUTE ON FUNCTION {PRIVATE_WRITES} TO interpret_ro")
            owner.execute(f"REVOKE EXECUTE ON FUNCTION {PRIVATE_WRITES} FROM PUBLIC")

            owner.execute("ALTER TABLE public.microstructure_event_tape RENAME COLUMN quote_seq TO missing_0021")
            with self.assertRaisesRegex(role.BoundaryError, "after migration 0021"):
                provision()
            owner.execute("ALTER TABLE public.microstructure_event_tape RENAME COLUMN missing_0021 TO quote_seq")
            with tempfile.TemporaryDirectory() as tmp:
                password_file = Path(tmp) / "fixture-only-reader-password"
                password_file.write_text(READER_PASSWORD + "\n", encoding="utf-8")
                outcome = subprocess.run(
                    [sys.executable, "-m", "market_service.commands.scenario_reader_role"],
                    env={"DATABASE_URL": dsn, role.PASSWORD_FILE_ENV: str(password_file),
                         role.SYMBOL_ENV: "SOLUSDT", role.VENUE_ENV: "futures"},
                    capture_output=True, text=True, timeout=15, check=False,
                )
            self.assertEqual(outcome.returncode, 0, outcome.stderr)
            self.assertNotIn(READER_PASSWORD, outcome.stderr + outcome.stdout)
            self.assertNotIn(OWNER_PASSWORD, outcome.stderr + outcome.stdout)
            asyncio.run(verify())

            for sym, venue in (("SOLUSDT", "futures"), ("BTCUSDT", "futures"), ("SOLUSDT", "spot")):
                owner.execute("""INSERT INTO public.microstructure_event_tape
                    (symbol, venue, update_id, exchange_ts_ms, received_ts_ms, payload)
                    VALUES (%s, %s, 10, 1, 2, '{}'::jsonb)""", (sym, venue))
                owner.execute("""INSERT INTO public.microstructure_capture_segment
                    (symbol, venue, segment_id, writer_session_id, segment_seq, open_reason,
                     state, opened_observer_ms, start_update_id)
                    VALUES (%s, %s, 'seg', 'writer', 1, 'bootstrap', 'open', 1, 8)""", (sym, venue))
                owner.execute("""INSERT INTO public.microstructure_capture_frame
                    (symbol, venue, segment_id, frame_seq, first_update_id, final_update_id,
                     book_update_id_before, book_update_id_after, exchange_ts_ms, received_ts_ms,
                     observer_ms, payload_digest)
                    VALUES (%s, %s, 'seg', 1, 9, 10, 8, 10, 1, 2, 2, 'fixture')""", (sym, venue))
                owner.execute("""INSERT INTO public.microstructure_capture_transition
                    (symbol, venue, transition_seq, segment_id, writer_session_id, observer_at_ms, to_state)
                    VALUES (%s, %s, 1, 'seg', 'writer', 1, 'running')""", (sym, venue))

            with reader() as conn:
                self.assertEqual(conn.execute("SHOW default_transaction_read_only").fetchone()[0], "on")
                conn.execute("SET scenario_provision.symbol = 'BTCUSDT'")
                conn.execute("SET scenario_provision.venue = 'spot'")
                for view in VIEWS:
                    self.assertEqual(conn.execute(f"SELECT symbol, venue FROM scenario_read.{view}").fetchall(),
                                     [("SOLUSDT", "futures")])
                    self.assertEqual(conn.execute(f"SELECT count(*) FROM scenario_read.{view} "
                                                  "WHERE symbol = 'BTCUSDT' OR venue = 'spot'").fetchone()[0], 0)
                with conn.transaction():
                    conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    self.assertEqual(conn.execute("SELECT count(*) FROM scenario_read.microstructure_capture_frame")
                                     .fetchone()[0], 1)
                # Do not mistake the default GUC for a grant boundary.
                conn.execute("SET default_transaction_read_only = off")
                for denied in (
                    *(f"SELECT * FROM public.{table}" for table in VIEWS),
                    *(f"SELECT * FROM public.{table}" for table in (
                        "substrate_calculation", "microstructure_evidence", "canonical_output", "agent_memory",
                        "governance_ledger", "runtime_telemetry_event",
                    )),
                    "UPDATE scenario_read.microstructure_event_tape SET venue = 'spot'",
                    "SELECT * FROM scenario_read.microstructure_event_tape FOR UPDATE",
                    "DELETE FROM scenario_read.microstructure_capture_segment",
                    "CREATE TEMP TABLE no_temp (a int)", "CREATE TABLE scenario_read.no_write (a int)",
                    "CREATE SCHEMA no_admin", "CREATE ROLE no_admin", "SET ROLE pg_read_all_data",
                    "SELECT pg_catalog.lo_create(0)",
                    "SELECT pg_catalog.pg_logical_emit_message(false, 'fixture', 'fixture'::text)",
                ):
                    with self.subTest(denied=denied), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                        conn.execute(denied)

            with reader(LEGACY_PASSWORD, "interpret_ro") as legacy:
                self.assertEqual(legacy.execute("SELECT count(*) FROM public.microstructure_event_tape")
                                 .fetchone()[0], 3)
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    legacy.execute("SELECT * FROM public.canonical_output")
                self.assertTrue(legacy.execute("SELECT has_database_privilege(current_database(), 'TEMP')").fetchone()[0])
            with self.assertRaisesRegex(role.BoundaryError, "session attributes"):
                asyncio.run(verify(LEGACY_PASSWORD, "interpret_ro"))

            drift_cases = (
                ("GRANT SELECT (symbol) ON public.microstructure_event_tape TO PUBLIC",
                 "REVOKE SELECT (symbol) ON public.microstructure_event_tape FROM PUBLIC", "outside"),
                ("GRANT SELECT ON public.agent_memory TO scenario_ro",
                 "REVOKE SELECT ON public.agent_memory FROM scenario_ro", "outside"),
                ("GRANT pg_read_all_data TO scenario_ro WITH INHERIT FALSE",
                 "REVOKE pg_read_all_data FROM scenario_ro", "assume"),
                ("GRANT UPDATE (venue) ON scenario_read.microstructure_capture_transition TO scenario_ro",
                 "REVOKE UPDATE (venue) ON scenario_read.microstructure_capture_transition FROM scenario_ro", "view"),
                ("CREATE FUNCTION public.extra_read() RETURNS int LANGUAGE SQL SECURITY DEFINER AS 'SELECT 1'",
                 "DROP FUNCTION public.extra_read()", "user-defined routine"),
                ("GRANT SET ON PARAMETER session_replication_role TO scenario_ro",
                 "REVOKE SET ON PARAMETER session_replication_role FROM scenario_ro", "administrative privileges"),
            )
            for grant, revoke, reason in drift_cases:
                with self.subTest(grant=grant):
                    owner.execute(grant)
                    try:
                        with self.assertRaisesRegex(role.BoundaryError, reason):
                            asyncio.run(verify())
                        with self.assertRaisesRegex(role.BoundaryError, reason):
                            provision(NEXT_PASSWORD)
                        with self.assertRaises(asyncpg.InvalidPasswordError):
                            asyncio.run(verify(NEXT_PASSWORD))
                    finally:
                        owner.execute(revoke)

            owner.execute("""CREATE OR REPLACE VIEW scenario_read.microstructure_capture_transition
                WITH (security_barrier = true, security_invoker = false) AS
                SELECT symbol, venue, transition_seq, segment_id, writer_session_id,
                       observer_at_ms, recorded_at, from_state, to_state, error_code
                  FROM public.microstructure_capture_transition WHERE venue = 'spot'""")
            with self.assertRaisesRegex(role.BoundaryError, "view definition"):
                asyncio.run(verify())
            provision(NEXT_PASSWORD)
            provision(NEXT_PASSWORD)
            asyncio.run(verify(NEXT_PASSWORD))
            with self.assertRaises(asyncpg.InvalidPasswordError):
                asyncio.run(verify())
            with reader(NEXT_PASSWORD) as conn:
                self.assertEqual(conn.execute("SELECT DISTINCT venue FROM scenario_read.microstructure_capture_transition")
                                 .fetchall(), [("futures",)])


if __name__ == "__main__":
    unittest.main()
