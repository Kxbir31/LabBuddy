"""Tests for services.classifier."""

import pytest

from services.classifier import classify_value, flag_to_status, is_critical_flag
from services.result_schemas import ParsedRange, RangeType, ResultStatus


def test_classify_value_two_sided_boundaries_are_normal() -> None:
    """Exact low and high bounds are NORMAL for TWO_SIDED ranges."""
    ref = ParsedRange(
        low=12.0, high=16.0, range_type=RangeType.TWO_SIDED, original_text="12-16"
    )
    assert classify_value(11.9, ref) == ResultStatus.LOW
    assert classify_value(12.0, ref) == ResultStatus.NORMAL
    assert classify_value(16.0, ref) == ResultStatus.NORMAL
    assert classify_value(16.1, ref) == ResultStatus.HIGH


def test_classify_value_upper_only_strict_and_inclusive() -> None:
    """Strict UPPER_ONLY treats value == high as HIGH; inclusive treats it as NORMAL."""
    strict_ref = ParsedRange(
        high=200.0,
        high_inclusive=False,
        range_type=RangeType.UPPER_ONLY,
        original_text="< 200",
    )
    assert classify_value(199.9, strict_ref) == ResultStatus.NORMAL
    assert classify_value(200.0, strict_ref) == ResultStatus.HIGH

    incl_ref = ParsedRange(
        high=200.0,
        high_inclusive=True,
        range_type=RangeType.UPPER_ONLY,
        original_text="<= 200",
    )
    assert classify_value(200.0, incl_ref) == ResultStatus.NORMAL
    assert classify_value(200.1, incl_ref) == ResultStatus.HIGH


def test_classify_value_lower_only_strict_and_inclusive() -> None:
    """Strict LOWER_ONLY treats value == low as LOW; inclusive treats it as NORMAL."""
    strict_ref = ParsedRange(
        low=40.0,
        low_inclusive=False,
        range_type=RangeType.LOWER_ONLY,
        original_text="> 40",
    )
    assert classify_value(40.0, strict_ref) == ResultStatus.LOW
    assert classify_value(40.1, strict_ref) == ResultStatus.NORMAL

    incl_ref = ParsedRange(
        low=40.0,
        low_inclusive=True,
        range_type=RangeType.LOWER_ONLY,
        original_text=">= 40",
    )
    assert classify_value(40.0, incl_ref) == ResultStatus.NORMAL
    assert classify_value(39.9, incl_ref) == ResultStatus.LOW


def test_classify_value_missing_or_unparseable_gives_unknown() -> None:
    """Unusable ranges always return UNKNOWN."""
    missing = ParsedRange(range_type=RangeType.MISSING, original_text="")
    bad = ParsedRange(range_type=RangeType.UNPARSEABLE, original_text="bad")
    assert classify_value(10.0, missing) == ResultStatus.UNKNOWN
    assert classify_value(10.0, bad) == ResultStatus.UNKNOWN


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        ("H", ResultStatus.HIGH),
        ("high", ResultStatus.HIGH),
        ("HH", ResultStatus.HIGH),
        ("L", ResultStatus.LOW),
        ("Low", ResultStatus.LOW),
        ("LL", ResultStatus.LOW),
        ("N", None),
        ("Normal", None),
        ("", None),
    ],
)
def test_flag_to_status(flag: str, expected: ResultStatus | None) -> None:
    """Printed lab flags map to HIGH, LOW, or None."""
    assert flag_to_status(flag) == expected


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        ("Critical", True),
        ("CRITICAL HIGH", True),
        ("panic", True),
        ("H", False),
        ("", False),
    ],
)
def test_is_critical_flag(flag: str, expected: bool) -> None:
    """Critical and panic keywords are detected case-insensitively."""
    assert is_critical_flag(flag) is expected
