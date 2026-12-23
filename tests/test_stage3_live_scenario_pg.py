"""Real PostgreSQL scenario-reader integration for the live OFI adapter.

Run through tests/scenario_live_fixture.sh, which starts a disposable PG16
cluster with Unix-socket access only and no network.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import unittest
from decimal import Decimal
from pathlib import Path

from market_service.commands import scenario_reader_role as role
from market_service.market_calculation.contracts import parse_request
from market_service.market_calculation.hermes_schema import SCENARIO_TOOL_SCHEMA
from market_service.microstructure.contracts import BestQuoteState, OrderBookEvent
from market_service.microstructure.ofi import event_contribution
from market_service.runtime.scenario_inputs import LiveScenarioEvaluator, PILOT_SCOPE

FIXTURE_SOCKET = "/scenario-pg-fixture-socket"
FIXTURE_DB = "scenario_live_fixture"
OWNER_PASSWORD = "owner-fixture-only-not-secret"
LEGACY_PASSWORD = "legacy-fixture-only-not-secret"
READER_PASSWORD = "reader-fixture-only-not-secret"
PRIVATE_WRITES = (
    "pg_catalog.lo_create(oid), pg_catalog.lo_creat(integer), "
    "pg_catalog.lo_from_bytea(oid, bytea), "
    "pg_catalog.pg_logical_emit_message(boolean, text, text), "
    "pg_catalog.pg_logical_emit_message(boolean, text, bytea)"
)


def _event(prev: BestQuoteState, current: BestQuoteState) -> OrderBookEvent:
    return OrderBookEvent(prev, current, event_contribution(prev, current))


def _quote(update_id: int, exchange_ms: int, bid: Decimal) -> BestQuoteState:
    return BestQuoteState(
        symbol=PILOT_SCOPE.symbol, venue=PILOT_SCOPE.venue, update_id=update_id,
        exchange_ts_ms=exchange_ms, received_ts_ms=exchange_ms + 1,
        bid_price=bid, bid_qty=Decimal("1"), ask_price=bid + Decimal("0.01"),
        ask_qty=Decimal("1"),
    )


class _FakeRedis:
    def __init__(self, status, transitions, events):
        self.status = status
        self.transitions = transitions
        self.events = events

    async def get(self, key):
        return json.dumps(self.status)

    async def xrevrange(self, key, **kwargs):
        return self.transitions

    async def xrange(self, key, **kwargs):
        return self.events

    async def aclose(self):
        return None


def _seed(owner) -> tuple[int, list[OrderBookEvent], list[dict]]:
    db_now = int(owner.execute(
        "SELECT CEIL(EXTRACT(EPOCH FROM now()) * 1000)::bigint"
    ).fetchone()[0])
    origin = (db_now // 10_000) * 10_000
    predecessor_ms = origin - 1_200_000
    opened_ms = origin - 1_300_000
    writer = "fixture-writer"
    segment_id = "fixture-seg"
    # predecessor quote/frame (seq 1) and 120 in-window quotes/frames (seq 2..121)
    quotes = [_quote(0, predecessor_ms - 10_000, Decimal("100.00")),
              _quote(1, predecessor_ms, Decimal("100.00"))]
    for index in range(2, 122):
        ts = origin - 1_190_000 + (index - 2) * 10_000
        quotes.append(_quote(index, ts, Decimal("100.01") if index % 2 else Decimal("100.00")))
    events = [_event(quotes[i - 1], quotes[i]) for i in range(1, len(quotes))]

    owner.execute("""DELETE FROM public.microstructure_event_tape
        WHERE symbol=%s AND venue=%s""", (PILOT_SCOPE.symbol, PILOT_SCOPE.venue))
    owner.execute("""DELETE FROM public.microstructure_capture_transition
        WHERE symbol=%s AND venue=%s""", (PILOT_SCOPE.symbol, PILOT_SCOPE.venue))
    owner.execute("""DELETE FROM public.microstructure_capture_frame
        WHERE symbol=%s AND venue=%s""", (PILOT_SCOPE.symbol, PILOT_SCOPE.venue))
    owner.execute("""DELETE FROM public.microstructure_capture_segment
        WHERE symbol=%s AND venue=%s""", (PILOT_SCOPE.symbol, PILOT_SCOPE.venue))
    owner.execute(
        """INSERT INTO public.microstructure_capture_segment
           (symbol, venue, segment_id, writer_session_id, segment_seq, open_reason,
            state, opened_observer_ms, opened_at, start_update_id,
            start_exchange_ts_ms, start_received_ts_ms, last_raw_seq, last_quote_seq,
            committed_update_id, committed_exchange_ts_ms, committed_received_ts_ms,
            committed_observer_ms, committed_at, config)
           VALUES (%s,%s,%s,%s,1,'bootstrap','open',%s,to_timestamp(%s/1000.0),
                   0,%s,%s,121,121,121,%s,%s,%s,to_timestamp(%s/1000.0),%s::jsonb)""",
        (PILOT_SCOPE.symbol, PILOT_SCOPE.venue, segment_id, writer, opened_ms, opened_ms,
         predecessor_ms - 100_000, predecessor_ms - 99_999, origin, origin,
         origin + 2, origin + 2, json.dumps({"policy_version": "capture-continuity-v2"})),
    )
    owner.execute(
        """INSERT INTO public.microstructure_capture_transition
           (symbol, venue, transition_seq, segment_id, writer_session_id,
            observer_at_ms, recorded_at, from_state, to_state, error_code)
           VALUES (%s,%s,1,%s,%s,%s,to_timestamp(%s/1000.0),NULL,'running',NULL)""",
        (PILOT_SCOPE.symbol, PILOT_SCOPE.venue, segment_id, writer, opened_ms, opened_ms),
    )
    for index, event in enumerate(events, start=1):
        quote = event.current
        owner.execute(
            """INSERT INTO public.microstructure_capture_frame
               (symbol, venue, segment_id, frame_seq, first_update_id, final_update_id,
                previous_update_id, book_update_id_before, book_update_id_after,
                exchange_ts_ms, received_ts_ms, observer_ms, produced_quote_seq,
                payload_digest)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (PILOT_SCOPE.symbol, PILOT_SCOPE.venue, segment_id, index,
             index, index, index - 1 if index > 1 else None,
             index - 1, index, quote.exchange_ts_ms, quote.received_ts_ms,
             quote.received_ts_ms + 1, index, f"fixture-{index}"),
        )
        owner.execute(
            """INSERT INTO public.microstructure_event_tape
               (symbol, venue, update_id, exchange_ts_ms, received_ts_ms, payload,
                segment_id, frame_seq, quote_seq, source_quality)
               VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,'exact_feed')""",
            (PILOT_SCOPE.symbol, PILOT_SCOPE.venue, quote.update_id, quote.exchange_ts_ms,
             quote.received_ts_ms, json.dumps(event.to_dict()), segment_id, index,
             index),
        )
    owner.commit()
    return origin, events, quotes


@unittest.skipUnless(
    os.environ.get("SCENARIO_LIVE_TEST_SOCKET_DIR") == FIXTURE_SOCKET,
    "requires dedicated Unix-socket PG16 fixture (no network)",
)
class LiveScenarioPostgresTests(unittest.TestCase):
    def test_live_ofi_uses_scoped_reader_views_and_proven_continuity(self):
        import asyncpg
        import psycopg
        from psycopg.conninfo import make_conninfo

        dsn = make_conninfo(
            host=FIXTURE_SOCKET, dbname=FIXTURE_DB, user="postgres",
            password=OWNER_PASSWORD, connect_timeout=5,
        )
        with psycopg.connect(dsn, autocommit=True) as owner:
            legacy = Path("db/reader_role.sql").read_text(encoding="utf-8")
            owner.execute(
                legacy.replace(":'pw'", f"'{LEGACY_PASSWORD}'").replace(':"db"', FIXTURE_DB)
            )
            owner.execute(f"GRANT TEMPORARY ON DATABASE {FIXTURE_DB} TO interpret_ro")
            owner.execute(f"REVOKE TEMPORARY ON DATABASE {FIXTURE_DB} FROM PUBLIC")
            owner.execute(f"GRANT EXECUTE ON FUNCTION {PRIVATE_WRITES} TO interpret_ro")
            owner.execute(f"REVOKE EXECUTE ON FUNCTION {PRIVATE_WRITES} FROM PUBLIC")
            role.provision(dsn, READER_PASSWORD, role.PILOT_SCOPE,
                           role.SQL_PATH.read_text(encoding="utf-8"))
            origin, events, quotes = _seed(owner)
            self.assertEqual(len(events), 121)

        now_ms = int(time.time() * 1000)
        status = {
            "schema_version": 1, "symbol": PILOT_SCOPE.symbol, "venue": PILOT_SCOPE.venue,
            "state": "running", "updated_at_ms": now_ms - 500,
        }
        transitions = [(
            f"{now_ms - 500}-0",
            {"payload": json.dumps({
                **status, "from_state": None, "to_state": "running",
                "updated_at_ms": now_ms - 500,
            })},
        )]
        redis_events = []
        for index, event in enumerate(events, start=1):
            redis_events.append((
                f"{event.current.received_ts_ms}-0",
                {"payload": json.dumps(event.to_dict())},
            ))
        redis = _FakeRedis(status, transitions, redis_events)

        request = parse_request(json.dumps({
            "schema_version": 1, "operation": "ofi_exceedance",
            "symbol": "SOLUSDT", "venue": "futures",
            "target_price": "101.005", "horizon": "15m",
            "interval_seconds": 10, "fit_window_minutes": 20,
            "distribution_lookback_minutes": 20,
        }).encode("utf-8"))

        async def run():
            pool = await asyncpg.create_pool(
                host=FIXTURE_SOCKET, database=FIXTURE_DB, user=role.ROLE,
                password=READER_PASSWORD, min_size=1, max_size=2, timeout=5,
            )
            evaluator = LiveScenarioEvaluator(
                redis=redis, postgres=pool, scope=PILOT_SCOPE, redis_prefix="marketflow",
            )
            try:
                await evaluator.verify_startup()
                return await evaluator.evaluate_live(request)
            finally:
                await pool.close()

        result = asyncio.run(run())
        self.assertEqual(result.status, "ok", result.reason)
        self.assertTrue(result.coverage["live_eligible"])
        self.assertEqual(result.coverage["continuity"], "proven")
        self.assertGreaterEqual(result.result["usable_windows"], 30)
        self.assertEqual(result.result["probability_note"],
                         "Historical flow exceedance is not a target-touch probability.")
        # The owner fixture did not need any request-time writes by the reader.
        self.assertEqual(SCENARIO_TOOL_SCHEMA["tools"][0]["exposed"], "market_scenario")


if __name__ == "__main__":
    unittest.main()
