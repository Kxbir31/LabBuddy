"""Deterministic transition detection between consecutive observations."""

import datetime

from database.models import HistoryPoint, TransitionRecord
from memory.comparability import are_results_comparable, reference_ranges_differ
from services.result_schemas import ResultStatus

TRANSITION_LABELS = {
    (ResultStatus.NORMAL, ResultStatus.NORMAL): "remained_normal",
    (ResultStatus.NORMAL, ResultStatus.LOW): "newly_abnormal",
    (ResultStatus.NORMAL, ResultStatus.HIGH): "newly_abnormal",
    (ResultStatus.LOW, ResultStatus.NORMAL): "returned_to_normal",
    (ResultStatus.HIGH, ResultStatus.NORMAL): "returned_to_normal",
    (ResultStatus.LOW, ResultStatus.LOW): "remained_abnormal",
    (ResultStatus.HIGH, ResultStatus.HIGH): "remained_abnormal",
    (ResultStatus.LOW, ResultStatus.HIGH): "abnormal_status_changed",
    (ResultStatus.HIGH, ResultStatus.LOW): "abnormal_status_changed",
}


def _compute_numeric_changes(
    previous_value: float | None, current_value: float | None
) -> tuple[float | None, float | None]:
    """Return (absolute_change, percent_change), or (None, None) if missing."""
    if previous_value is None or current_value is None:
        return None, None
    absolute_change = current_value - previous_value
    if previous_value == 0.0:
        return absolute_change, None
    percent_change = (absolute_change / abs(previous_value)) * 100.0
    return absolute_change, percent_change


def build_transition(
    previous: HistoryPoint, current: HistoryPoint
) -> TransitionRecord | None:
    """Build a TransitionRecord for two comparable observations, or None."""
    if not are_results_comparable(previous, current):
        return None

    label = TRANSITION_LABELS.get((previous.status, current.status))
    if label is None or current.parameter_id is None:
        return None

    absolute_change, percent_change = _compute_numeric_changes(
        previous.value_canonical, current.value_canonical
    )
    return TransitionRecord(
        report_id=current.report_id,
        previous_report_id=previous.report_id,
        parameter_id=current.parameter_id,
        label=label,
        previous_status=previous.status,
        current_status=current.status,
        previous_value_canonical=previous.value_canonical,
        current_value_canonical=current.value_canonical,
        absolute_change=absolute_change,
        percent_change=percent_change,
        range_differs=reference_ranges_differ(previous, current),
        created_at=datetime.datetime.now(datetime.timezone.utc),
    )
