-- Interpret reader role — the Postgres half of the runtime shell's boundary.
--
-- Run as the database owner, idempotently, with psql variables:
--
--   psql -v ON_ERROR_STOP=1 -v pw="$PG_READER_PASSWORD" -v db=marketflow \
--        -f db/reader_role.sql
--
-- The grants ARE the boundary: the agent's probe can read three tables and
-- nothing else. `default_transaction_read_only` means even a future grant
-- cannot turn this credential into a write path, and the statement timeout
-- keeps one bad query from sitting on a lock.

DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'interpret_ro') THEN
        CREATE ROLE interpret_ro LOGIN;
    END IF;
END
$$;

ALTER ROLE interpret_ro WITH LOGIN PASSWORD :'pw';
ALTER ROLE interpret_ro SET default_transaction_read_only = on;
ALTER ROLE interpret_ro SET statement_timeout = '5s';
ALTER ROLE interpret_ro NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS;

-- Start from nothing, then grant exactly the declared surface. The REVOKE is
-- what makes a re-run converge instead of accumulating privileges.
REVOKE ALL PRIVILEGES ON ALL TABLES IN SCHEMA public FROM interpret_ro;
REVOKE ALL PRIVILEGES ON SCHEMA public FROM interpret_ro;

GRANT CONNECT ON DATABASE :"db" TO interpret_ro;
GRANT USAGE ON SCHEMA public TO interpret_ro;
GRANT SELECT ON
    substrate_calculation,
    microstructure_evidence,
    microstructure_event_tape,
    microstructure_capture_segment,
    microstructure_capture_frame,
    microstructure_capture_transition
TO interpret_ro;

-- Prove the boundary rather than assume it: the closed tables must be
-- unreadable by this role.
DO $$
BEGIN
    IF has_table_privilege('interpret_ro', 'canonical_output', 'SELECT')
       OR has_table_privilege('interpret_ro', 'agent_memory', 'SELECT')
       OR has_table_privilege('interpret_ro', 'governance_ledger', 'SELECT')
       OR has_table_privilege('interpret_ro', 'runtime_telemetry_event', 'SELECT')
    THEN
        RAISE EXCEPTION 'interpret_ro can read a closed table — grants are wrong';
    END IF;
    IF NOT has_table_privilege('interpret_ro', 'microstructure_event_tape', 'SELECT') THEN
        RAISE EXCEPTION 'interpret_ro cannot read the tape — grants are wrong';
    END IF;
    IF NOT has_table_privilege('interpret_ro', 'microstructure_capture_segment', 'SELECT')
       OR NOT has_table_privilege('interpret_ro', 'microstructure_capture_frame', 'SELECT')
       OR NOT has_table_privilege('interpret_ro', 'microstructure_capture_transition', 'SELECT')
    THEN
        RAISE EXCEPTION 'interpret_ro cannot read capture continuity — grants are wrong';
    END IF;
END
$$;
