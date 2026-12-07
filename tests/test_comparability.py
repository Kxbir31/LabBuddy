"""Tests for memory.comparability."""

import datetime

from database.models import HistoryPoint
from memory.comparability import are_results_comparable, reference_ranges_differ
from services.result_schemas import (
    ExtractionMethod,
    ParseStatus,
    RangeType,
    RawResultCandidate,
    ResultStatus,
    SourceInfo,
)
from services.result_validator import build_parsed_result
from services.test_catalog import load_catalog


def _point(**overrides: object) -> HistoryPoint:
    """Build a HistoryPoint with sensible defaults for comparability tests."""
    defaults: dict[str, object] = {
        "report_id": 1,
        "report_date": datetime.date(2026, 1, 10),
        "lab_name": "City Lab",
        "result_id": 1,
        "test_id": "CBC_WBC",
        "original_name": "WBC",
        "value": 7.5,
        "value_canonical": 7.5,
        "unit": "10^3/uL",
        "unit_normalized": "10^3/uL",
        "ref_original_text": "4 - 11",
        "ref_type": RangeType.TWO_SIDED,
        "ref_low_canonical": 4.0,
        "ref_high_canonical": 11.0,
        "ref_low_inclusive": True,
        "ref_high_inclusive": True,
        "status": ResultStatus.NORMAL,
        "parse_status": ParseStatus.VERIFIED,
        "lab_flag": "",
        "is_lab_critical": False,
        "is_excluded": False,
    }
    defaults.update(overrides)
    return HistoryPoint(**defaults)


def test_are_results_comparable_valid_cases() -> None:
    """Same test_id and canonical unit with verified usable status are comparable."""
    prev = _point(value=7500.0, unit="cells/cumm", value_canonical=7.5)
    curr = _point(report_id=2, value=8.0, unit="10^3/uL", value_canonical=8.0)
    assert are_results_comparable(prev, curr) is True


def test_are_results_comparable_rejects_ineligible_pairs() -> None:
    """Different test_id, missing canonical/unit, NEEDS_REVIEW, UNKNOWN, or excluded fail."""
    base = _point()
    assert are_results_comparable(base, _point(test_id="CBC_RBC")) is False
    assert are_results_comparable(base, _point(value_canonical=None)) is False
    assert are_results_comparable(base, _point(unit_normalized=None)) is False
    assert (
        are_results_comparable(base, _point(parse_status=ParseStatus.NEEDS_REVIEW))
        is False
    )
    assert are_results_comparable(base, _point(status=ResultStatus.UNKNOWN)) is False
    assert are_results_comparable(base, _point(is_excluded=True)) is False
    assert are_results_comparable(base, _point(unit_normalized="mmol/L")) is False


def test_unit_normalized_invariant_via_validator() -> None:
    """Different printed units mapping to the same canonical unit are comparable."""
    catalog = load_catalog()
    cumm = build_parsed_result(
        RawResultCandidate(
            name_text="WBC",
            value_text="7500",
            unit_text="cells/cumm",
            range_text="4000 - 11000",
            source=SourceInfo(
                page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=""
            ),
        ),
        catalog,
    )
    std = build_parsed_result(
        RawResultCandidate(
            name_text="WBC",
            value_text="8.0",
            unit_text="10^3/uL",
            range_text="4.0 - 11.0",
            source=SourceInfo(
                page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=""
            ),
        ),
        catalog,
    )
    assert cumm.unit_normalized == "10^3/uL"
    assert std.unit_normalized == "10^3/uL"
    p1 = _point(
        value=cumm.value,
        value_canonical=cumm.value_canonical,
        unit=cumm.unit,
        unit_normalized=cumm.unit_normalized,
    )
    p2 = _point(
        report_id=2,
        value=std.value,
        value_canonical=std.value_canonical,
        unit=std.unit,
        unit_normalized=std.unit_normalized,
    )
    assert are_results_comparable(p1, p2) is True


def test_reference_ranges_differ_missing_bounds_cases() -> None:
    """Missing lower or upper bounds on one-sided ranges are compared accurately."""
    upper_200 = _point(
        ref_type=RangeType.UPPER_ONLY, ref_low_canonical=None, ref_high_canonical=200.0
    )
    upper_150 = _point(
        ref_type=RangeType.UPPER_ONLY, ref_low_canonical=None, ref_high_canonical=150.0
    )
    lower_40 = _point(
        ref_type=RangeType.LOWER_ONLY, ref_low_canonical=40.0, ref_high_canonical=None
    )
    lower_50 = _point(
        ref_type=RangeType.LOWER_ONLY, ref_low_canonical=50.0, ref_high_canonical=None
    )

    assert reference_ranges_differ(upper_200, upper_200) is False
    assert reference_ranges_differ(upper_200, upper_150) is True
    assert reference_ranges_differ(lower_40, lower_40) is False
    assert reference_ranges_differ(lower_40, lower_50) is True
    assert reference_ranges_differ(upper_200, lower_40) is True


def test_reference_ranges_differ_cases() -> None:
    """Range type, canonical bounds, inclusivity, and float tolerance are checked."""
    base = _point()
    assert reference_ranges_differ(base, _point()) is False
    assert reference_ranges_differ(base, _point(ref_low_canonical=4.0 + 1e-11)) is False
    assert reference_ranges_differ(base, _point(ref_low_canonical=5.0)) is True
    assert reference_ranges_differ(base, _point(ref_high_canonical=12.0)) is True
    assert reference_ranges_differ(base, _point(ref_low_canonical=None)) is True
    assert reference_ranges_differ(base, _point(ref_low_inclusive=False)) is True
    assert reference_ranges_differ(base, _point(ref_high_inclusive=False)) is True
    assert (
        reference_ranges_differ(
            base, _point(ref_type=RangeType.UPPER_ONLY, ref_low_canonical=None)
        )
        is True
    )
