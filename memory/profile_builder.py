"""Deterministic builder for longitudinal TestProfile summaries."""

import datetime

from database.models import HistoryPoint, TestProfile
from services.result_schemas import ParseStatus, ResultStatus

ABNORMAL_STATUSES = frozenset({ResultStatus.LOW, ResultStatus.HIGH})
USABLE_STATUSES = frozenset({ResultStatus.LOW, ResultStatus.HIGH, ResultStatus.NORMAL})


def _filter_usable_history(
    parameter_id: str, history: list[HistoryPoint]
) -> list[HistoryPoint]:
    """Keep only verified, non-excluded observations matching parameter_id with canonical data.

    Observations missing `value_canonical` or `unit_normalized` are excluded
    so `times_seen`, `times_abnormal`, `baseline_value_canonical`, and streaks
    only reflect fully comparable measurements.
    """
    return [
        point
        for point in history
        if point.parameter_id == parameter_id
        and not point.is_excluded
        and point.parse_status == ParseStatus.VERIFIED
        and point.unit_normalized is not None
        and point.value_canonical is not None
        and point.status in USABLE_STATUSES
    ]


def _compute_streak_length(history: list[HistoryPoint]) -> int:
    """Count consecutive abnormal observations backwards from the latest point."""
    streak = 0
    for point in reversed(history):
        if point.status in ABNORMAL_STATUSES:
            streak += 1
        else:
            break
    return streak


def _determine_watch_state(latest: HistoryPoint, streak_length: int) -> str:
    """Determine watch_state, giving lab_critical precedence over other states."""
    if latest.is_lab_critical:
        return "lab_critical"
    if latest.status == ResultStatus.NORMAL:
        return "normal"
    if streak_length > 1:
        return "persistent_abnormal"
    return "abnormal"


def build_test_profile(
    user_id: str, parameter_id: str, history: list[HistoryPoint]
) -> TestProfile:
    """Build a TestProfile from verified chronological history for parameter_id."""
    usable = _filter_usable_history(parameter_id, history)
    if not usable:
        raise ValueError(
            f"Cannot build test profile for {parameter_id}: history is empty."
        )

    abnormal_points = [point for point in usable if point.status in ABNORMAL_STATUSES]
    streak_length = _compute_streak_length(usable)
    latest = usable[-1]

    return TestProfile(
        user_id=user_id,
        parameter_id=parameter_id,
        times_seen=len(usable),
        times_abnormal=len(abnormal_points),
        baseline_value_canonical=usable[0].value_canonical,
        current_status=latest.status,
        streak_length=streak_length,
        first_abnormal_date=abnormal_points[0].report_date if abnormal_points else None,
        last_abnormal_date=abnormal_points[-1].report_date if abnormal_points else None,
        last_report_id=latest.report_id,
        watch_state=_determine_watch_state(latest, streak_length),
        updated_at=datetime.datetime.now(datetime.timezone.utc),
    )
