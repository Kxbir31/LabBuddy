"""Comparability checks for pairs of longitudinal lab observations."""

import math

from database.models import HistoryPoint
from services.result_schemas import ParseStatus, ResultStatus

USABLE_STATUSES = frozenset({ResultStatus.LOW, ResultStatus.HIGH, ResultStatus.NORMAL})
BOUND_TOLERANCE = 1e-9


def _is_eligible_point(point: HistoryPoint) -> bool:
    """Return True if a single observation is verified, non-excluded, and usable.

    Invariant: Phase 3 sets `unit_normalized` to the catalog entry's
    `canonical_unit` only when the printed unit matches a known alias, and
    leaves it `None` otherwise.
    """
    if point.is_excluded:
        return False
    if point.parse_status != ParseStatus.VERIFIED:
        return False
    if point.parameter_id is None or point.unit_normalized is None:
        return False
    if point.value_canonical is None:
        return False
    return point.status in USABLE_STATUSES


def are_results_comparable(previous: HistoryPoint, current: HistoryPoint) -> bool:
    """Return True only when two observations can be validly compared."""
    if not _is_eligible_point(previous) or not _is_eligible_point(current):
        return False
    if previous.parameter_id != current.parameter_id:
        return False
    return previous.unit_normalized == current.unit_normalized


def _bounds_differ(first: float | None, second: float | None) -> bool:
    """Compare two optional numeric bounds using a small float tolerance."""
    if first is None and second is None:
        return False
    if first is None or second is None:
        return True
    return not math.isclose(first, second, rel_tol=0.0, abs_tol=BOUND_TOLERANCE)


def reference_ranges_differ(previous: HistoryPoint, current: HistoryPoint) -> bool:
    """Return True if canonical reference type, bounds, or inclusivity differ."""
    if previous.ref_type != current.ref_type:
        return True
    if previous.ref_low_inclusive != current.ref_low_inclusive:
        return True
    if previous.ref_high_inclusive != current.ref_high_inclusive:
        return True
    if _bounds_differ(previous.ref_low_canonical, current.ref_low_canonical):
        return True
    return _bounds_differ(previous.ref_high_canonical, current.ref_high_canonical)
