"""The inclusive open-interest change rule shared by the OI probe and signals."""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext

from .fitting_common import ARITHMETIC

OI_MOVE_PCT = 1.0


def _count(value: object) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        number = Decimal(str(value))
        if number.is_finite() and number >= 0 and math.isfinite(float(number)):
            return number
    except (InvalidOperation, OverflowError, ValueError):
        pass
    return None


@dataclass(frozen=True, slots=True)
class InterestChange:
    current: float | None
    prior: float | None
    fraction: float | None
    crossed: bool


def interest_change(current: object, prior: object) -> InterestChange:
    """Compare the exact decimal counts before converting to published units.

    The current level can be measured as zero. A missing or zero prior leaves
    the percentage undefined and cannot trigger the change rule.
    """
    end, start = _count(current), _count(prior)
    if end is None or not start:
        return InterestChange(float(end) if end is not None else None,
                              float(start) if start is not None else None, None, False)
    with localcontext(ARITHMETIC):
        delta = end - start
        fraction = float(delta / start)
        crossed = abs(delta) * 100 >= start * Decimal(str(OI_MOVE_PCT))
    if not math.isfinite(fraction):
        return InterestChange(float(end), float(start), None, False)
    return InterestChange(float(end), float(start), fraction, crossed)
