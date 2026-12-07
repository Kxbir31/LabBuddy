"""Tests for memory.transition_engine."""

import datetime

import pytest

from database.models import HistoryPoint
from memory.transition_engine import build_transition
from services.result_schemas import ParseStatus, RangeType, ResultStatus


def _point(
    report_id: int,
    status: ResultStatus,
    value_canonical: float | None = 14.0,
    ref_low: float | None = 12.0,
    ref_high: float | None = 16.0,
    unit_normalized: str | None = "g/dL",
) -> HistoryPoint:
    """Create a HistoryPoint for transition engine tests."""
    return HistoryPoint(
        report_id=report_id,
        report_date=datetime.date(2026, 1, report_id),
        lab_name="City Lab",
        result_id=report_id,
        test_id="CBC_HEMOGLOBIN",
        original_name="Hemoglobin",
        value=value_canonical,
        value_canonical=value_canonical,
        unit="g/dL",
        unit_normalized=unit_normalized,
        ref_original_text=f"{ref_low} - {ref_high}",
        ref_type=RangeType.TWO_SIDED,
        ref_low_canonical=ref_low,
        ref_high_canonical=ref_high,
        ref_low_inclusive=True,
        ref_high_inclusive=True,
        status=status,
        parse_status=ParseStatus.VERIFIED,
        lab_flag="",
        is_lab_critical=False,
        is_excluded=False,
    )


@pytest.mark.parametrize(
    ("prev_status", "curr_status", "expected_label"),
    [
        (ResultStatus.NORMAL, ResultStatus.NORMAL, "remained_normal"),
        (ResultStatus.NORMAL, ResultStatus.LOW, "newly_abnormal"),
        (ResultStatus.NORMAL, ResultStatus.HIGH, "newly_abnormal"),
        (ResultStatus.LOW, ResultStatus.NORMAL, "returned_to_normal"),
        (ResultStatus.HIGH, ResultStatus.NORMAL, "returned_to_normal"),
        (ResultStatus.LOW, ResultStatus.LOW, "remained_abnormal"),
        (ResultStatus.HIGH, ResultStatus.HIGH, "remained_abnormal"),
        (ResultStatus.LOW, ResultStatus.HIGH, "abnormal_status_changed"),
        (ResultStatus.HIGH, ResultStatus.LOW, "abnormal_status_changed"),
    ],
)
def test_build_transition_all_labels(
    prev_status: ResultStatus, curr_status: ResultStatus, expected_label: str
) -> None:
    """Every status pair produces the exact required transition label."""
    prev = _point(1, prev_status, value_canonical=10.0)
    curr = _point(2, curr_status, value_canonical=15.0)
    transition = build_transition(prev, curr)
    assert transition is not None
    assert transition.label == expected_label
    assert transition.previous_report_id == 1
    assert transition.report_id == 2
    assert transition.previous_status == prev_status
    assert transition.current_status == curr_status
    assert transition.absolute_change == 5.0
    assert transition.percent_change == 50.0


def test_build_transition_negative_and_zero_previous_and_range_differs() -> None:
    """Negative change, zero previous value, and range differences compute accurately."""
    prev = _point(
        1, ResultStatus.LOW, value_canonical=11.5, ref_low=12.0, ref_high=16.0
    )
    curr = _point(
        2, ResultStatus.NORMAL, value_canonical=11.5, ref_low=11.0, ref_high=15.0
    )
    t_range = build_transition(prev, curr)
    assert t_range is not None
    assert t_range.label == "returned_to_normal"
    assert t_range.absolute_change == 0.0
    assert t_range.range_differs is True

    zero_prev = _point(1, ResultStatus.NORMAL, value_canonical=0.0)
    neg_curr = _point(2, ResultStatus.NORMAL, value_canonical=5.0)
    t_zero = build_transition(zero_prev, neg_curr)
    assert t_zero is not None
    assert t_zero.absolute_change == 5.0
    assert t_zero.percent_change is None


def test_build_transition_returns_none_for_incomparable() -> None:
    """Missing canonical value or unrecognized unit returns None."""
    prev = _point(1, ResultStatus.NORMAL, value_canonical=None)
    curr = _point(2, ResultStatus.NORMAL, value_canonical=14.0)
    assert build_transition(prev, curr) is None
    assert (
        build_transition(_point(1, ResultStatus.NORMAL, unit_normalized=None), curr)
        is None
    )
