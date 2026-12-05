"""Tests for services.range_parser."""

import pytest

from services.range_parser import parse_reference_range
from services.result_schemas import RangeType


@pytest.mark.parametrize(
    ("raw_text", "expected_type", "expected_low", "expected_high"),
    [
        ("12.0 - 16.0", RangeType.TWO_SIDED, 12.0, 16.0),
        ("12-16", RangeType.TWO_SIDED, 12.0, 16.0),
        ("12.0 \u2013 16.0", RangeType.TWO_SIDED, 12.0, 16.0),
        ("12.0 \u2014 16.0", RangeType.TWO_SIDED, 12.0, 16.0),
        ("12 to 16", RangeType.TWO_SIDED, 12.0, 16.0),
        ("13.0 - 17.0 g/dL", RangeType.TWO_SIDED, 13.0, 17.0),
        ("< 200", RangeType.UPPER_ONLY, None, 200.0),
        ("<200", RangeType.UPPER_ONLY, None, 200.0),
        ("<= 5.0", RangeType.UPPER_ONLY, None, 5.0),
        ("\u2264 5", RangeType.UPPER_ONLY, None, 5.0),
        ("Up to 5.0", RangeType.UPPER_ONLY, None, 5.0),
        ("Upto 5", RangeType.UPPER_ONLY, None, 5.0),
        ("Less than 200", RangeType.UPPER_ONLY, None, 200.0),
        ("Below 200", RangeType.UPPER_ONLY, None, 200.0),
        ("Upto 40 U/L", RangeType.UPPER_ONLY, None, 40.0),
        ("> 40", RangeType.LOWER_ONLY, 40.0, None),
        (">= 40", RangeType.LOWER_ONLY, 40.0, None),
        ("\u2265 40", RangeType.LOWER_ONLY, 40.0, None),
        ("Greater than 40", RangeType.LOWER_ONLY, 40.0, None),
        ("Above 40", RangeType.LOWER_ONLY, 40.0, None),
        ("More than 40", RangeType.LOWER_ONLY, 40.0, None),
        ("", RangeType.MISSING, None, None),
        ("-", RangeType.MISSING, None, None),
        ("--", RangeType.MISSING, None, None),
        ("NA", RangeType.MISSING, None, None),
        ("N/A", RangeType.MISSING, None, None),
        ("Optimal: <100 / Near optimal: 100-129", RangeType.UNPARSEABLE, None, None),
        ("M: 13-17 F: 12-15", RangeType.UNPARSEABLE, None, None),
        ("16.0 - 12.0", RangeType.UNPARSEABLE, None, None),
        ("Not established", RangeType.UNPARSEABLE, None, None),
    ],
)
def test_parse_reference_range_all_forms(
    raw_text: str,
    expected_type: RangeType,
    expected_low: float | None,
    expected_high: float | None,
) -> None:
    """All supported, missing, and unparseable range strings behave as specified."""
    parsed = parse_reference_range(raw_text)
    assert parsed.range_type == expected_type
    assert parsed.low == expected_low
    assert parsed.high == expected_high
    assert parsed.original_text == raw_text


@pytest.mark.parametrize(
    ("raw_text", "expected_low_incl", "expected_high_incl"),
    [
        ("<200", False, False),
        ("<=200", False, True),
        ("Up to 5", False, True),
        ("Below 5", False, False),
        (">40", False, False),
        (">=40", True, False),
    ],
)
def test_parse_reference_range_inclusive_flags(
    raw_text: str, expected_low_incl: bool, expected_high_incl: bool
) -> None:
    """Strict vs inclusive operators set low_inclusive and high_inclusive."""
    parsed = parse_reference_range(raw_text)
    if parsed.range_type == RangeType.UPPER_ONLY:
        assert parsed.high_inclusive is expected_high_incl
    else:
        assert parsed.low_inclusive is expected_low_incl
