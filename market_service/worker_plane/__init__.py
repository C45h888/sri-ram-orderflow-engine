"""Shared worker-plane scaffolding for the calculation and analysis planes.

The two worker planes are siblings: they run different registries on separate
Redis keyspaces, but share the same process lifecycle, control-plane response
shapes, supervisor-key health checks, and bounded read projections. This
package owns those shared mechanics so the two plane entry points stay thin.
"""

from __future__ import annotations

from market_service.worker_plane.healthcheck import (
    check_starvation,
    check_workers,
    run_container_healthcheck,
)

__all__ = [
    "check_starvation",
    "check_workers",
    "run_container_healthcheck",
]
