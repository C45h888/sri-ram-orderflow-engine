"""Durable capture continuity ledger for Stage 2C.

Revision ID: 0021_capture_continuity
Revises: 0020_drop_dead_chains
Create Date: 2026-12-22

Adds segment/epoch, raw-frame, quality-transition and watermark persistence
for the WebSocket microstructure capture. Existing ``microstructure_event_tape``
rows remain valid legacy rows with NULL provenance and are never treated as
continuity-proven.
"""

from alembic import op

revision = "0021_capture_continuity"
down_revision = "0020_drop_dead_chains"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE microstructure_event_tape
            ADD COLUMN IF NOT EXISTS segment_id TEXT,
            ADD COLUMN IF NOT EXISTS frame_seq BIGINT,
            ADD COLUMN IF NOT EXISTS quote_seq BIGINT,
            ADD COLUMN IF NOT EXISTS source_quality TEXT;
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS microstructure_event_tape_quote_seq_uidx
            ON microstructure_event_tape (symbol, venue, segment_id, quote_seq)
            WHERE segment_id IS NOT NULL;
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS microstructure_event_tape_segment_idx
            ON microstructure_event_tape (symbol, venue, segment_id, exchange_ts_ms);
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS microstructure_capture_segment (
            symbol TEXT NOT NULL,
            venue TEXT NOT NULL,
            segment_id TEXT NOT NULL,
            writer_session_id TEXT NOT NULL,
            segment_seq BIGINT NOT NULL,
            open_reason TEXT NOT NULL,
            close_reason TEXT,
            state TEXT NOT NULL CHECK (state IN ('open', 'closed')),
            opened_observer_ms BIGINT NOT NULL,
            opened_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            closed_observer_ms BIGINT,
            closed_at TIMESTAMPTZ,
            start_update_id BIGINT NOT NULL,
            start_exchange_ts_ms BIGINT,
            start_received_ts_ms BIGINT,
            last_raw_seq BIGINT NOT NULL DEFAULT 0,
            last_quote_seq BIGINT NOT NULL DEFAULT 0,
            committed_update_id BIGINT,
            committed_exchange_ts_ms BIGINT,
            committed_received_ts_ms BIGINT,
            committed_observer_ms BIGINT,
            committed_at TIMESTAMPTZ,
            config JSONB NOT NULL DEFAULT '{}'::jsonb,
            PRIMARY KEY (symbol, venue, segment_id),
            UNIQUE (symbol, venue, segment_seq)
        );
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS microstructure_capture_segment_open_uidx
            ON microstructure_capture_segment (symbol, venue)
            WHERE state = 'open';
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS microstructure_capture_frame (
            symbol TEXT NOT NULL,
            venue TEXT NOT NULL,
            segment_id TEXT NOT NULL,
            frame_seq BIGINT NOT NULL,
            first_update_id BIGINT NOT NULL,
            final_update_id BIGINT NOT NULL,
            previous_update_id BIGINT,
            book_update_id_before BIGINT NOT NULL,
            book_update_id_after BIGINT NOT NULL,
            exchange_ts_ms BIGINT NOT NULL,
            received_ts_ms BIGINT NOT NULL,
            observer_ms BIGINT NOT NULL,
            committed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            produced_quote_seq BIGINT,
            payload_digest TEXT NOT NULL,
            PRIMARY KEY (symbol, venue, segment_id, frame_seq)
        );
        """
    )
    op.execute(
        """
        CREATE INDEX IF NOT EXISTS microstructure_capture_frame_window_idx
            ON microstructure_capture_frame (symbol, venue, segment_id, exchange_ts_ms);
        """
    )
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS microstructure_capture_transition (
            symbol TEXT NOT NULL,
            venue TEXT NOT NULL,
            transition_seq BIGINT NOT NULL,
            segment_id TEXT,
            writer_session_id TEXT NOT NULL,
            observer_at_ms BIGINT NOT NULL,
            recorded_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            from_state TEXT,
            to_state TEXT NOT NULL,
            error_code TEXT,
            PRIMARY KEY (symbol, venue, transition_seq)
        );
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS microstructure_capture_transition;")
    op.execute("DROP TABLE IF EXISTS microstructure_capture_frame;")
    op.execute("DROP TABLE IF EXISTS microstructure_capture_segment;")
    op.execute("DROP INDEX IF EXISTS microstructure_event_tape_segment_idx;")
    op.execute("DROP INDEX IF EXISTS microstructure_event_tape_quote_seq_uidx;")
    op.execute(
        """
        ALTER TABLE microstructure_event_tape
            DROP COLUMN IF EXISTS source_quality,
            DROP COLUMN IF EXISTS quote_seq,
            DROP COLUMN IF EXISTS frame_seq,
            DROP COLUMN IF EXISTS segment_id;
        """
    )
