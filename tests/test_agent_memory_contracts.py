"""Contract tests for the AgentMemory typed-row surface."""

from __future__ import annotations

import unittest
import uuid

from market_service.runtime.contracts import (
    AGENT_MEMORY_SCHEMA_VERSION,
    AgentMemory,
    ValidMemoryKinds,
)

SESSION_ID = str(uuid.uuid4())
RUN_ID = str(uuid.uuid4())


def _memory(**overrides) -> AgentMemory:
    base = dict(
        session_id=SESSION_ID,
        kind="observation",
        content="spot buy share rose above 62%",
        run_id=RUN_ID,
        title="buy-share test",
        importance=6.0,
        tags=("sol", "flow"),
        evidence_refs=("canonical_state.analysis.analysis.demand.decomposition",),
    )
    base.update(overrides)
    return AgentMemory(**base)


class AgentMemoryContractTests(unittest.TestCase):
    def test_round_trip_preserves_all_fields(self):
        m = _memory()
        m.validate()
        m2 = AgentMemory.from_mapping(m.to_dict())
        self.assertEqual(m, m2)
        self.assertEqual(m2.schema_version, AGENT_MEMORY_SCHEMA_VERSION)

    def test_from_mapping_defaults(self):
        m = AgentMemory.from_mapping({"session_id": SESSION_ID, "kind": "fact", "content": "x"})
        self.assertTrue(m.memory_id)
        self.assertEqual(m.importance, 5.0)
        self.assertFalse(m.forgotten)
        self.assertIsNone(m.run_id)

    def test_validation_rejects_bad_kind(self):
        with self.assertRaises(ValueError):
            _memory(kind="not-a-kind").validate()

    def test_validation_rejects_empty_content(self):
        with self.assertRaises(ValueError):
            _memory(content="  ").validate()

    def test_validation_rejects_importance_out_of_range(self):
        with self.assertRaises(ValueError):
            _memory(importance=11.0).validate()


if __name__ == "__main__":
    unittest.main()
