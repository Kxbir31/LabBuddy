"""Tests for memory.profile_builder."""

import datetime

import pytest

from database.models import HistoryPoint
from memory.profile_builder import build_test_profile
from services.result_schemas import ParseStatus, RangeType, ResultStatus


def _point(
    report_id: int,
    report_date: datetime.date,
    status: ResultStatus,
    value_canonical: float = 14.0,
    is_critical: bool = False,
) -> HistoryPoint:
    """Build a HistoryPoint for profile builder tests."""
    return HistoryPoint(
        report_id=report_id,
        report_date=report_date,
        lab_name="City Lab",
        result_id=report_id,
        test_id="CBC_HEMOGLOBIN",
        original_name="Hemoglobin",
        value=value_canonical,
        value_canonical=value_canonical,
        unit="g/dL",
        unit_normalized="g/dL",
        ref_original_text="12 - 16",
        ref_type=RangeType.TWO_SIDED,
        ref_low_canonical=12.0,
        ref_high_canonical=16.0,
        ref_low_inclusive=True,
        ref_high_inclusive=True,
        status=status,
        parse_status=ParseStatus.VERIFIED,
        lab_flag="Critical" if is_critical else "",
        is_lab_critical=is_critical,
        is_excluded=False,
    )


def test_build_test_profile_all_normal() -> None:
    """All normal observations yield streak 0, normal watch_state, and baseline."""
    history = [
        _point(1, datetime.date(2026, 1, 1), ResultStatus.NORMAL, 13.0),
        _point(2, datetime.date(2026, 2, 1), ResultStatus.NORMAL, 14.5),
    ]
    profile = build_test_profile("u1", "CBC_HEMOGLOBIN", history)
    assert profile.times_seen == 2
    assert profile.times_abnormal == 0
    assert profile.baseline_value_canonical == 13.0
    assert profile.current_status == ResultStatus.NORMAL
    assert profile.streak_length == 0
    assert profile.first_abnormal_date is None
    assert profile.last_abnormal_date is None
    assert profile.last_report_id == 2
    assert profile.watch_state == "normal"


def test_build_test_profile_streaks_and_resets() -> None:
    """Streaks count consecutive abnormal results (LOW->HIGH continues, NORMAL resets)."""
    d1, d2, d3, d4 = (
        datetime.date(2026, 1, 1),
        datetime.date(2026, 2, 1),
        datetime.date(2026, 3, 1),
        datetime.date(2026, 4, 1),
    )
    single_abn = build_test_profile(
        "u1", "CBC_HEMOGLOBIN",
        [_point(1, d1, ResultStatus.NORMAL, 13.0), _point(2, d2, ResultStatus.LOW, 11.0)],
    )
    assert single_abn.streak_length == 1
    assert single_abn.watch_state == "abnormal"

    low_to_high = build_test_profile(
        "u1", "CBC_HEMOGLOBIN",
        [
            _point(1, d1, ResultStatus.NORMAL, 13.0),
            _point(2, d2, ResultStatus.LOW, 11.0),
            _point(3, d3, ResultStatus.HIGH, 17.5),
        ],
    )
    assert low_to_high.streak_length == 2
    assert low_to_high.times_abnormal == 2
    assert low_to_high.first_abnormal_date == d2
    assert low_to_high.last_abnormal_date == d3
    assert low_to_high.watch_state == "persistent_abnormal"

    reset = build_test_profile(
        "u1", "CBC_HEMOGLOBIN",
        [
            _point(1, d1, ResultStatus.LOW, 11.0),
            _point(2, d2, ResultStatus.HIGH, 17.5),
            _point(3, d3, ResultStatus.NORMAL, 14.0),
            _point(4, d4, ResultStatus.LOW, 11.5),
        ],
    )
    assert reset.streak_length == 1
    assert reset.times_abnormal == 3
    assert reset.first_abnormal_date == d1
    assert reset.last_abnormal_date == d4


def test_build_test_profile_critical_flag_takes_precedence() -> None:
    """Lab critical flag sets watch_state='lab_critical' regardless of streak."""
    profile = build_test_profile(
        "u1", "CBC_HEMOGLOBIN",
        [_point(1, datetime.date(2026, 1, 1), ResultStatus.LOW, 5.0, is_critical=True)],
    )
    assert profile.watch_state == "lab_critical"


def test_build_test_profile_empty_history_raises() -> None:
    """Empty history raises ValueError instead of fabricating a profile."""
    with pytest.raises(ValueError, match="empty"):
        build_test_profile("u1", "CBC_HEMOGLOBIN", [])
