import asyncio
import io
import json
import unittest
import uuid
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, patch

from market_service.commands import run_archive as cli
from market_service.runtime.capture_scope import capture_scope


RUN_ID = uuid.UUID("61be1adc-f06b-4ca0-a6fe-69dd3c7025ba")
SCOPE = capture_scope("solusdt", "futures")


class ArchiveTests(unittest.TestCase):
    def test_exact_frozen_answer_and_null_round_trip(self):
        for value in (None, "", "\n  frozen → answer\n"):
            with self.subTest(value=value), patch.object(cli, "PostgresRuntimeStore") as factory, \
                    redirect_stdout(io.StringIO()) as out:
                store = factory.return_value
                store.read_canonical_output = AsyncMock(return_value={**SCOPE.to_state(), "run_id": RUN_ID,
                                                                        "answer_text": value})
                store.close = AsyncMock()
                self.assertEqual(cli.main(["answer", "SOLUSDT", "--venue", "perps", "--run-id", str(RUN_ID)]), 0)
                store.read_canonical_output.assert_awaited_once_with(run_id=str(RUN_ID))
                store.close.assert_awaited_once()
            self.assertEqual(json.loads(out.getvalue())["answer_text"], value)

    def test_same_id_in_wrong_scope_is_not_returned(self):
        with patch.object(cli, "PostgresRuntimeStore") as factory:
            store = factory.return_value
            store.read_canonical_output = AsyncMock(return_value={"symbol": "ETHUSDT", "venue": "futures",
                                                                    "run_id": RUN_ID, "answer_text": "secret"})
            store.close = AsyncMock()
            result = asyncio.run(cli.read_archive(SCOPE, RUN_ID, answer_only=False))
        self.assertEqual(result["status"], "not_found")
        self.assertIsNone(result["record"])
        store.read_canonical_output.assert_awaited_once_with(run_id=str(RUN_ID))
