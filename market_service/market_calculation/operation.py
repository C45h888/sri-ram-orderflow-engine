"""Pure execution interface shared by the registered calculation families."""

from __future__ import annotations

from bisect import bisect_left
from dataclasses import dataclass
from typing import Any, Callable, Literal

from market_service.microstructure.contracts import OrderBookEvent
from market_service.runtime.scope import Scope

from .contracts import Reason, ScopedRequest
from .frame import MAX_ROWS, FrozenFrame
from .inputs import FrozenInputs

POLICY_VERSION = "offline-fixture-v2"
NonOK = Literal["insufficient", "refused", "error"]


class DomainDisposition(Exception):
    """An understood operation could not produce its success body."""

    def __init__(self, status: NonOK, code: str, **details: Any) -> None:
        super().__init__(code)
        self.status = status
        self.reason = Reason(code, details)


@dataclass(frozen=True, slots=True)
class LiveAttestation:
    """Trusted proof of the captured span available at the fixed read cutoff.

    The adapter sets this only after verifying durable continuity and fresh
    capture state. The proven end can precede the read clock. A wire request
    cannot supply or override this object.
    """

    scope: Scope
    window_start_ms: int
    window_end_ms: int
    read_at_ms: int
    continuity_policy: str
    findings: tuple[str, ...] = ()


def insufficient(code: str, **details: Any) -> DomainDisposition:
    return DomainDisposition("insufficient", code, **details)


def refused(code: str, **details: Any) -> DomainDisposition:
    return DomainDisposition("refused", code, **details)


def failed(code: str, **details: Any) -> DomainDisposition:
    return DomainDisposition("error", code, **details)


@dataclass(slots=True)
class RunContext:
    inputs: FrozenInputs
    anchor: OrderBookEvent
    coverage: dict[str, Any]

    @property
    def frame(self) -> FrozenFrame:
        return self.inputs.frame

    @property
    def as_of_ms(self) -> int:
        return self.anchor.current.exchange_ts_ms

    @property
    def spans(self) -> list[dict[str, Any]]:
        return [span.to_replay_span() for span in self.frame.exclusions]

    def window(self, lookback_ms: int, *, predecessor: bool = False) -> tuple[OrderBookEvent, ...]:
        """Anchor-inclusive event slice; a predecessor is context, not a sample."""
        if type(lookback_ms) is not int or lookback_ms <= 0:
            raise ValueError("invalid operation lookback")
        events = self.frame.events
        start = bisect_left(events, self.as_of_ms - lookback_ms, key=_exchange_time)
        return events[max(0, start - int(predecessor)):]


def _exchange_time(event: OrderBookEvent) -> int:
    return event.current.exchange_ts_ms


@dataclass(frozen=True, slots=True)
class Operation:
    request_type: type[ScopedRequest]
    parse: Callable[[dict[str, Any]], ScopedRequest]
    run: Callable[[Any, RunContext], dict[str, Any]]
    method_version: str
    max_rows: int = MAX_ROWS
    policy_version: str = POLICY_VERSION

    @property
    def name(self) -> str:
        return self.request_type.operation
