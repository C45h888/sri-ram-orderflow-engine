-- Post-0021, operator-only: python -m market_service.commands.scenario_reader_role
-- The command supplies the validated scope, runs this inside a transaction,
-- verifies the effective ACLs, and only then rotates the credential/commits.
-- No base-table or PUBLIC ACLs outside scenario_read are modified.
-- Operator prerequisite, in this database only (retain required privileges
-- on existing clients with explicit grants before removing the PUBLIC grant):
--   REVOKE TEMPORARY ON DATABASE <target database> FROM PUBLIC;
--   REVOKE EXECUTE ON FUNCTION pg_catalog.lo_create(oid),
--     pg_catalog.lo_creat(integer), pg_catalog.lo_from_bytea(oid, bytea),
--     pg_catalog.pg_logical_emit_message(boolean, text, text),
--     pg_catalog.pg_logical_emit_message(boolean, text, bytea) FROM PUBLIC;

SET LOCAL search_path = pg_catalog;
SET LOCAL lock_timeout = '5s';
SELECT pg_advisory_xact_lock(1568730231, 1);

DO $provision$
DECLARE
    capture_symbol text := current_setting('scenario_provision.symbol');
    capture_venue text := current_setting('scenario_provision.venue');
    view_name text;
    definition_hash text;
BEGIN
    IF capture_symbol <> 'SOLUSDT' OR capture_venue <> 'futures' THEN
        RAISE EXCEPTION 'unsupported scenario capture scope';
    END IF;
    IF NOT EXISTS (
        SELECT FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba
        WHERE d.datname = current_database() AND r.rolname = current_user
    ) THEN
        RAISE EXCEPTION 'scenario provisioning requires the current database owner';
    END IF;

    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'scenario_ro') THEN
        CREATE ROLE scenario_ro NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB
            NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 4;
    END IF;

    CREATE SCHEMA IF NOT EXISTS scenario_read;
    REVOKE ALL ON SCHEMA scenario_read FROM PUBLIC;
    GRANT USAGE ON SCHEMA scenario_read TO scenario_ro;
    EXECUTE format('GRANT CONNECT ON DATABASE %I TO scenario_ro', current_database());

    -- Plain definer views with security-barrier predicates, never an
    -- invoker/query parameter. Do not inherit newly added base columns.
    EXECUTE format($view$
        CREATE OR REPLACE VIEW scenario_read.microstructure_event_tape
            WITH (security_barrier = true, security_invoker = false) AS
        SELECT symbol, venue, update_id, exchange_ts_ms, received_ts_ms, payload,
               captured_at, segment_id, frame_seq, quote_seq, source_quality
          FROM public.microstructure_event_tape
         WHERE symbol = %L AND venue = %L
    $view$, capture_symbol, capture_venue);

    EXECUTE format($view$
        CREATE OR REPLACE VIEW scenario_read.microstructure_capture_segment
            WITH (security_barrier = true, security_invoker = false) AS
        SELECT symbol, venue, segment_id, writer_session_id, segment_seq,
               open_reason, close_reason, state, opened_observer_ms, opened_at,
               closed_observer_ms, closed_at, start_update_id, start_exchange_ts_ms,
               start_received_ts_ms, last_raw_seq, last_quote_seq, committed_update_id,
               committed_exchange_ts_ms, committed_received_ts_ms, committed_observer_ms,
               committed_at, config
          FROM public.microstructure_capture_segment
         WHERE symbol = %L AND venue = %L
    $view$, capture_symbol, capture_venue);

    EXECUTE format($view$
        CREATE OR REPLACE VIEW scenario_read.microstructure_capture_frame
            WITH (security_barrier = true, security_invoker = false) AS
        SELECT symbol, venue, segment_id, frame_seq, first_update_id, final_update_id,
               previous_update_id, book_update_id_before, book_update_id_after,
               exchange_ts_ms, received_ts_ms, observer_ms, committed_at,
               produced_quote_seq, payload_digest
          FROM public.microstructure_capture_frame
         WHERE symbol = %L AND venue = %L
    $view$, capture_symbol, capture_venue);

    EXECUTE format($view$
        CREATE OR REPLACE VIEW scenario_read.microstructure_capture_transition
            WITH (security_barrier = true, security_invoker = false) AS
        SELECT symbol, venue, transition_seq, segment_id, writer_session_id,
               observer_at_ms, recorded_at, from_state, to_state, error_code
          FROM public.microstructure_capture_transition
         WHERE symbol = %L AND venue = %L
    $view$, capture_symbol, capture_venue);

    FOREACH view_name IN ARRAY ARRAY[
        'microstructure_event_tape', 'microstructure_capture_segment',
        'microstructure_capture_frame', 'microstructure_capture_transition'
    ] LOOP
        EXECUTE format('REVOKE ALL ON scenario_read.%I FROM PUBLIC', view_name);
        EXECUTE format('GRANT SELECT ON scenario_read.%I TO scenario_ro', view_name);
        -- Stamp the canonical deparse with pg_catalog-only search_path. This
        -- detects accidental definition changes, not a malicious database owner.
        definition_hash := encode(sha256(convert_to(pg_get_viewdef(
            format('scenario_read.%I', view_name)::regclass, false), 'UTF8')), 'hex');
        EXECUTE format('COMMENT ON VIEW scenario_read.%I IS %L', view_name,
            'scenario-pg-v1:' || capture_symbol || '/' || capture_venue || ':' || definition_hash);
    END LOOP;
END
$provision$;

ALTER ROLE scenario_ro SET search_path TO pg_catalog, scenario_read;
ALTER ROLE scenario_ro SET default_transaction_read_only = on;
ALTER ROLE scenario_ro SET statement_timeout = '2s';
ALTER ROLE scenario_ro SET lock_timeout = '250ms';
ALTER ROLE scenario_ro SET idle_in_transaction_session_timeout = '3s';
ALTER ROLE scenario_ro LOGIN CONNECTION LIMIT 4;
