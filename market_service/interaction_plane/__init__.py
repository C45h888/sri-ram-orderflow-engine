"""Canonical interaction plane — probe envelope budgets/parsing and poller control.

Package layout:

* ``budgets`` — char roofs, list caps, truncation markers
* ``parsing`` — deterministic parsing layer (Python parses, the model cites)
* ``stores``  — store construction + venue (one opener)
* ``control`` — poller control plane (Redis control keys only)

The model-control prompt layer, the old inner/outer segment vocabulary and
the harness segment-read seam were retired with the old OO runtime. The
runtime probe speaks ``parsing.wrap_result``; operator commands use
``control`` / ``stores``.
"""

from __future__ import annotations

from market_service.interaction_plane import budgets, control, parsing, stores
from market_service.interaction_plane.budgets import INTERACTION_SCHEMA_VERSION
from market_service.interaction_plane.parsing import empty_read, wrap_result

__all__ = [
    "INTERACTION_SCHEMA_VERSION",
    "budgets",
    "control",
    "empty_read",
    "parsing",
    "stores",
    "wrap_result",
]
