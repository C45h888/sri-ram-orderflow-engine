"""Shared test fixtures: suite-wide determinism guards (test-only).

The narration extraction-tier flag is process-global observability: a full
narrate_cycle in one test file would otherwise leak its last tier into the
next file's recorded ``narration_tiers`` (order-dependent goldens).
Reset per test; production behavior untouched.
"""

from __future__ import annotations

import sys

import pytest


@pytest.fixture(autouse=True)
def _suite_determinism(monkeypatch):
    # Reset legacy tests that have loaded the narration module, including
    # mixed files. Never import it to collect or run a neutral test. A first
    # import inside a test starts with the default None and needs no reset.
    llm = sys.modules.get("market_service.nooa_harness.engine.llm")
    if llm is not None:
        monkeypatch.setattr(llm, "LAST_EXTRACTION_TIER", None)
