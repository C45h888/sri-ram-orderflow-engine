"""Provision (or verify) the dedicated Route A Postgres reader boundary.

Run separately after migration 0021 as the authorized owner of the target DB.
The owner command needs DATABASE_URL; the runtime helpers do not read it.
Run the runtime verification on the actual reader connection before admitting
work. Always use schema-qualified named queries in read-only transactions.

On a stock Postgres database, first audit any other clients that rely on
PUBLIC TEMP or large-object creation. Preserve their required privileges with
explicit grants (including interpret_ro if retaining its effective TEMP
privilege), then remove those PUBLIC grants in the target DB. Provisioning
checks rather than modifying those shared ACLs. Restrict scenario_ro in HBA to
its intended app database and require SCRAM authentication on its data plane.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from market_service.runtime.scope import Scope

ROLE = "scenario_ro"
SCHEMA = "scenario_read"
PILOT_SCOPE = Scope("SOLUSDT", "futures")
SYMBOL_ENV = "SCENARIO_CAPTURE_SYMBOL"
VENUE_ENV = "SCENARIO_CAPTURE_VENUE"
PASSWORD_ENV = "PG_SCENARIO_READER_PASSWORD"
PASSWORD_FILE_ENV = "PG_SCENARIO_READER_PASSWORD_FILE"
SQL_PATH = Path("db/scenario_reader_role.sql")
log = logging.getLogger(__name__)


class ConfigurationError(ValueError):
    """A sanitized configuration error suitable for operator logs."""


class BoundaryError(RuntimeError):
    """The expected store privilege boundary could not be proved."""


def capture_scope(env: Mapping[str, str] | None = None) -> Scope:
    env = os.environ if env is None else env
    try:
        scope = Scope(env.get(SYMBOL_ENV, ""), env.get(VENUE_ENV, ""))
    except ValueError:
        scope = None
    if scope != PILOT_SCOPE:
        raise ConfigurationError(f"set {SYMBOL_ENV} and {VENUE_ENV} to SOLUSDT/futures")
    return scope


def reader_password(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    if (PASSWORD_ENV in env) == (PASSWORD_FILE_ENV in env):
        raise ConfigurationError(f"set exactly one of {PASSWORD_ENV} or {PASSWORD_FILE_ENV}")

    if PASSWORD_FILE_ENV in env:
        try:
            path = Path(env[PASSWORD_FILE_ENV])
            if not path.is_absolute() or not path.is_file():
                raise ValueError
            with path.open("rb") as handle:
                raw = handle.read(1027)
            if raw.endswith(b"\n"):
                raw = raw[:-1].removesuffix(b"\r")
            password = raw.decode("utf-8")
        except (OSError, ValueError):
            raise ConfigurationError(f"cannot read a credential from {PASSWORD_FILE_ENV}") from None
    else:
        password = env[PASSWORD_ENV]

    if (not password.isprintable() or any(char.isspace() for char in password)
            or not 16 <= len(password.encode("utf-8")) <= 1024):
        raise ConfigurationError(
            "scenario password must be 16–1024 UTF-8 bytes without whitespace or controls"
        )
    return password


# Run with search_path=pg_catalog. All result codes are static; the query
# never returns market data, untrusted catalog strings or credential material.
_CHECK_SQL = """
WITH target AS (
    SELECT d.oid AS db, d.datdba AS owner, r.oid AS reader, r.*
      FROM pg_database d LEFT JOIN pg_roles r ON r.rolname = 'scenario_ro'
     WHERE d.datname = current_database()
), expected(name) AS (
    VALUES ('microstructure_event_tape'), ('microstructure_capture_segment'),
           ('microstructure_capture_frame'), ('microstructure_capture_transition')
), views AS (
    SELECT c.* FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid
     WHERE n.nspname = 'scenario_read' AND c.relname IN (SELECT name FROM expected)
), other_relations AS (
    SELECT c.oid, c.relkind FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid
     WHERE n.nspname NOT IN ('pg_catalog', 'information_schema', 'pg_toast')
       AND c.oid NOT IN (SELECT oid FROM views)
)
SELECT CASE
    WHEN reader IS NULL OR NOT rolcanlogin OR rolinherit OR rolsuper OR rolcreatedb
         OR rolcreaterole OR rolreplication OR rolbypassrls OR rolconnlimit <> 4
         OR NOT COALESCE(rolconfig @> ARRAY[
            'default_transaction_read_only=on', 'statement_timeout=2s', 'lock_timeout=250ms',
            'idle_in_transaction_session_timeout=3s', 'search_path=pg_catalog, scenario_read'
         ], false)
         OR EXISTS (SELECT FROM pg_db_role_setting WHERE setrole = reader AND setdatabase = db)
        THEN 'role_attributes'
    WHEN EXISTS (SELECT FROM pg_auth_members m WHERE m.member = reader)
        THEN 'role_membership'
    WHEN EXISTS (
        SELECT FROM pg_shdepend
         WHERE refclassid = 'pg_authid'::regclass AND refobjid = reader AND deptype = 'o'
    ) THEN 'role_ownership'
    WHEN has_database_privilege(reader, db, 'TEMPORARY') THEN 'database_temporary'
    WHEN has_database_privilege(reader, db, 'CREATE, CONNECT WITH GRANT OPTION')
         OR NOT has_database_privilege(reader, db, 'CONNECT') THEN 'database_privileges'
    WHEN EXISTS (
        SELECT FROM pg_parameter_acl p, LATERAL aclexplode(p.paracl) a
         WHERE a.grantee IN (0, reader)
    ) OR EXISTS (
        SELECT FROM pg_class c JOIN pg_namespace n ON c.relnamespace = n.oid
         -- pg_settings has a built-in UPDATE rule enforcing the ordinary SET
         -- checks; extra privileged SET grants are checked in pg_parameter_acl.
         WHERE n.nspname = 'pg_catalog' AND c.relkind IN ('r','v') AND c.relname <> 'pg_settings'
           AND (has_table_privilege(reader, c.oid, 'INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR has_any_column_privilege(reader, c.oid, 'INSERT,UPDATE,REFERENCES'))
    ) THEN 'administrative_privileges'
    WHEN EXISTS (SELECT FROM pg_namespace n WHERE has_schema_privilege(reader, n.oid, 'CREATE'))
         OR NOT EXISTS (
            SELECT FROM pg_namespace n WHERE n.nspname = 'scenario_read' AND n.nspowner = owner
               AND has_schema_privilege(reader, n.oid, 'USAGE')
               AND NOT has_schema_privilege(reader, n.oid, 'USAGE WITH GRANT OPTION')
         ) THEN 'schema_privileges'
    WHEN (SELECT count(*) FROM views) <> (SELECT count(*) FROM expected)
         OR EXISTS (
           SELECT FROM views v
            WHERE v.relkind <> 'v' OR v.relowner <> owner OR v.relhastriggers
               OR NOT COALESCE(v.reloptions @> ARRAY['security_barrier=true','security_invoker=false'], false)
               OR NOT has_table_privilege(reader, v.oid, 'SELECT')
               OR has_table_privilege(reader, v.oid,
                   'SELECT WITH GRANT OPTION,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
               OR has_any_column_privilege(reader, v.oid, 'SELECT WITH GRANT OPTION,INSERT,UPDATE,REFERENCES')
               OR obj_description(v.oid, 'pg_class') IS DISTINCT FROM
                   'scenario-pg-v1:SOLUSDT/futures:' || encode(sha256(convert_to(
                       pg_get_viewdef(v.oid, false), 'UTF8')), 'hex')
         ) THEN 'view_boundary'
    WHEN EXISTS (
        SELECT FROM other_relations rel WHERE CASE
            WHEN rel.relkind = 'S' THEN has_sequence_privilege(reader, rel.oid, 'USAGE,SELECT,UPDATE')
            WHEN rel.relkind IN ('r','p','v','m','f') THEN
                has_table_privilege(reader, rel.oid, 'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                OR has_any_column_privilege(reader, rel.oid, 'SELECT,INSERT,UPDATE,REFERENCES')
            ELSE false END
    ) THEN 'closed_relation'
    WHEN EXISTS (
        SELECT FROM pg_proc p JOIN pg_namespace n ON p.pronamespace = n.oid
         WHERE (n.nspname NOT IN ('pg_catalog', 'information_schema')
                OR p.oid >= '16384'::oid)
           AND has_schema_privilege(reader, n.oid, 'USAGE')
           AND has_function_privilege(reader, p.oid, 'EXECUTE')
    ) THEN 'user_routine'
    WHEN EXISTS (
        SELECT FROM pg_proc p JOIN pg_namespace n ON p.pronamespace = n.oid
         WHERE n.nspname = 'pg_catalog' AND p.proname IN (
             'lo_creat','lo_create','lo_from_bytea','lo_import','lo_export','pg_logical_emit_message'
         ) AND has_function_privilege(reader, p.oid, 'EXECUTE')
    ) OR EXISTS (
        SELECT FROM pg_largeobject_metadata m, LATERAL aclexplode(m.lomacl) a
         WHERE a.grantee IN (0, reader)
    ) THEN 'persistent_object_privileges'
    WHEN EXISTS (
        SELECT FROM pg_foreign_data_wrapper f WHERE has_foreign_data_wrapper_privilege(reader, f.oid, 'USAGE')
    ) OR EXISTS (
        SELECT FROM pg_foreign_server f WHERE has_server_privilege(reader, f.oid, 'USAGE')
    ) THEN 'foreign_data_privileges'
END FROM target
"""

_REASONS = {
    "role_attributes": "unexpected scenario login attributes or database-specific settings",
    "role_membership": "scenario login can inherit or assume another role",
    "role_ownership": "scenario login owns a database object",
    "database_temporary": "scenario login can create temporary objects (check PUBLIC TEMP on target DB)",
    "database_privileges": "unexpected scenario database privileges",
    "administrative_privileges": "scenario login has parameter or catalog administrative privileges",
    "schema_privileges": "unexpected scenario schema privileges or ownership",
    "view_boundary": "scenario view definition, privileges, or ownership drift",
    "closed_relation": "scenario login has privileges on a relation outside the view allowlist",
    "user_routine": "scenario login can execute a user-defined routine",
    "persistent_object_privileges": "scenario login has large-object or WAL-write privileges (check PUBLIC EXECUTE)",
    "foreign_data_privileges": "scenario login can use a foreign data wrapper or server",
}


def _assert_boundary(reason: str | None) -> None:
    if reason is not None:
        raise BoundaryError(_REASONS.get(reason, "unexpected scenario privilege-check result"))


_CHECK_SESSION_SQL = """
SELECT current_user = 'scenario_ro' AND session_user = 'scenario_ro'
       AND current_setting('default_transaction_read_only') = 'on'
       AND current_setting('transaction_read_only') = 'on'
       AND current_setting('statement_timeout') = '2s'
       AND current_setting('lock_timeout') = '250ms'
       AND current_setting('idle_in_transaction_session_timeout') = '3s'
"""


async def verify_reader_connection(conn: Any, scope: Scope) -> None:
    """Verify a newly authenticated asyncpg connection before serving requests."""
    if scope != PILOT_SCOPE:
        raise ConfigurationError("scenario reader does not support that configured scope")
    if not await conn.fetchval(_CHECK_SESSION_SQL):
        raise BoundaryError("unexpected authenticated scenario session attributes")
    async with conn.transaction(readonly=True):
        await conn.execute("SET LOCAL search_path = pg_catalog")
        row = await conn.fetchrow(_CHECK_SQL)
        if row is None:
            raise BoundaryError("could not resolve target database for scenario verification")
        _assert_boundary(row[0])


_INSTALL_PASSWORD_SQL = """
DO $rotate$
BEGIN
    EXECUTE 'ALTER ROLE scenario_ro PASSWORD ' ||
        quote_literal(current_setting('scenario_provision.verifier'));
    PERFORM set_config('scenario_provision.verifier', '', true);
EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION 'scenario password rotation was rejected';
END
$rotate$
"""


def provision(dsn: str, password: str, scope: Scope, sql: str) -> None:
    """Run one atomic owner transaction with sanitized stage-specific errors."""
    import psycopg

    if scope != PILOT_SCOPE:
        raise ConfigurationError("scenario provisioning does not support that configured scope")
    stage = "connect as the authorized database owner"
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
            stage = "configure scoped views and role after migration 0021"
            cur.execute("SET LOCAL search_path = pg_catalog")
            cur.execute(
                "SELECT set_config('scenario_provision.symbol', %s, true), "
                "set_config('scenario_provision.venue', %s, true)",
                (scope.symbol, scope.venue),
            )
            cur.execute(sql)
            stage = "check effective reader privileges"
            cur.execute(_CHECK_SQL)
            row = cur.fetchone()
            if row is None:
                raise BoundaryError("could not resolve target database for scenario verification")
            _assert_boundary(row[0])

            stage = "rotate credential using safe database parameter logging"
            # libpq creates the SCRAM verifier locally. No plaintext or verifier
            # appears in client-side SQL or argv. Suppress bind value logging
            # before carrying even the verifier to Postgres as a bound value.
            cur.execute("SELECT current_setting('log_parameter_max_length') = '0'")
            if not cur.fetchone()[0]:
                cur.execute("SET LOCAL log_parameter_max_length = 0")
            cur.execute("SET LOCAL log_parameter_max_length_on_error = 0")
            verifier = conn.pgconn.encrypt_password(
                password.encode("utf-8"), ROLE.encode("ascii"), b"scram-sha-256"
            ).decode("ascii")
            cur.execute("SELECT set_config('scenario_provision.verifier', %s, true)", (verifier,))
            cur.execute(_INSTALL_PASSWORD_SQL)
            stage = "commit scenario-reader configuration"
    except psycopg.Error:
        raise BoundaryError(f"could not {stage}") from None


def main(argv: Sequence[str] = ()) -> int:
    parser = argparse.ArgumentParser(
        description="Provision the Postgres scenario reader after migration 0021 as DB owner"
    )
    parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        scope, password = capture_scope(), reader_password()
        dsn = os.environ.get("DATABASE_URL", "").strip()
        if not dsn:
            raise ConfigurationError("DATABASE_URL is required for the scenario owner command")
        sql = SQL_PATH.read_text(encoding="utf-8")
        provision(dsn, password, scope, sql)
    except (ConfigurationError, BoundaryError) as exc:
        log.error("scenario reader was not provisioned: %s", exc)
        return 1
    except (OSError, UnicodeError, ImportError):
        log.error("scenario reader was not provisioned: missing or unreadable SQL/driver")
        return 1
    log.info("scenario reader provisioned and verified for SOLUSDT/futures")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
