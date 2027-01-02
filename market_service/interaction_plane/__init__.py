"""Canonical interaction plane — the sole gate for every model entry.

Package layout (no monolith):

* ``segments`` — the one vocabulary (inner + outer models)
* ``budgets`` — char roofs, list caps, truncation markers
* ``parsing`` — DETERMINISTIC PARSING LAYER (Python parses, model cites)
* ``prompts`` — MODEL CONTROL LAYER (designated prompt + stdout header)
* ``stores`` — store construction + venue (one opener)
* ``reads`` — async segment reads (warm / ledger / history / micro)
* ``control`` — poller control plane

Boundary: reads never compute, never invoke workers.

The Hermes-facing shell-out adapter (``cli``), its tool manifest
(``manifest``), and the CLI inference trigger (``trigger``) were pruned when
the interaction surface moved to the runtime's native tool plane: the
operator surface is the stage-2 operator command modules
(``commands.poller_control``, ``operator_inspect``, ``fit_evidence``,
``worker_control``, ``target``, ``run_archive``, ``probe_cli``), the agent
surface is the probe (``runtime.probe``), and the two no longer share a
second CLI.
"""

from __future__ import annotations

from market_service.interaction_plane import (
    budgets,
    control,
    parsing,
    prompts,
    reads,
    segments,
    stores,
)
from market_service.interaction_plane.budgets import (
    INTERACTION_PROMPT_VERSION,
    INTERACTION_SCHEMA_VERSION,
)
from market_service.interaction_plane.parsing import empty_read, wrap_result
from market_service.interaction_plane.prompts import (
    attach_header,
    build_interaction_prompt,
)

__all__ = [
    "INTERACTION_PROMPT_VERSION",
    "INTERACTION_SCHEMA_VERSION",
    "attach_header",
    "budgets",
    "build_interaction_prompt",
    "control",
    "empty_read",
    "parsing",
    "prompts",
    "reads",
    "segments",
    "stores",
    "wrap_result",
]
