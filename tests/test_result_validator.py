"""Tests for services.result_validator."""

import pytest

from services.result_schemas import (
    REASON_AMBIGUOUS_TEST_NAME,
    REASON_IMPLAUSIBLE_VALUE,
    REASON_LAB_FLAG_DISAGREES,
    REASON_MISSING_RANGE,
    REASON_MISSING_UNIT,
    REASON_QUALIFIED_VALUE,
    REASON_UNIT_NOT_RECOGNIZED,
    REASON_UNMAPPED_TEST_NAME,
    REASON_UNPARSEABLE_RANGE,
    REASON_VALUE_NOT_NUMERIC,
    ExtractionMethod,
    ParseStatus,
    RawResultCandidate,
    ResultStatus,
    SourceInfo,
)
from services.result_validator import build_parsed_result
from services.test_catalog import load_catalog


def _make_candidate(
    name: str = "Hemoglobin",
    value: str = "14.2",
    unit: str = "g/dL",
    ref_range: str = "13.0 - 17.0",
    flag: str = "",
) -> RawResultCandidate:
    """Build a RawResultCandidate for validator unit tests."""
    return RawResultCandidate(
        name_text=name,
        value_text=value,
        unit_text=unit,
        range_text=ref_range,
        flag_text=flag,
        source=SourceInfo(
            page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=name
        ),
    )


def test_verified_result_has_no_reasons() -> None:
    """A clean row produces VERIFIED status and empty review_reasons."""
    catalog = load_catalog()
    result = build_parsed_result(_make_candidate(), catalog)
    assert result.parse_status == ParseStatus.VERIFIED
    assert result.review_reasons == []
    assert result.status == ResultStatus.NORMAL
    assert result.unit_normalized == "g/dL"


@pytest.mark.parametrize(
    ("candidate_kwargs", "expected_reason"),
    [
        ({"name": "Unknown Test"}, REASON_UNMAPPED_TEST_NAME),
        ({"name": "Neutrophils", "unit": ""}, REASON_AMBIGUOUS_TEST_NAME),
        ({"value": "Negative"}, REASON_VALUE_NOT_NUMERIC),
        ({"value": "<0.5"}, REASON_QUALIFIED_VALUE),
        ({"unit": ""}, REASON_MISSING_UNIT),
        ({"unit": "kg/L"}, REASON_UNIT_NOT_RECOGNIZED),
        ({"ref_range": ""}, REASON_MISSING_RANGE),
        ({"ref_range": "M: 13-17 F: 12-15"}, REASON_UNPARSEABLE_RANGE),
        ({"value": "142.0"}, REASON_IMPLAUSIBLE_VALUE),
        ({"value": "14.2", "flag": "H"}, REASON_LAB_FLAG_DISAGREES),
    ],
)
def test_reason_codes_mark_needs_review(
    candidate_kwargs: dict[str, str], expected_reason: str
) -> None:
    """Each validation failure adds its exact reason code and NEEDS_REVIEW."""
    catalog = load_catalog()
    result = build_parsed_result(_make_candidate(**candidate_kwargs), catalog)
    assert result.parse_status == ParseStatus.NEEDS_REVIEW
    assert expected_reason in result.review_reasons


def test_critical_flag_is_detected() -> None:
    """Critical lab flags set is_lab_critical=True."""
    catalog = load_catalog()
    result = build_parsed_result(
        _make_candidate(value="4.5", flag="Critical Low"), catalog
    )
    assert result.is_lab_critical is True
    assert result.status == ResultStatus.LOW


@pytest.mark.parametrize(
    ("name", "value", "unit", "ref_range", "expected_canonical", "expected_status"),
    [
        ("WBC", "7500", "cells/cumm", "4000 - 11000", 7.5, ParseStatus.VERIFIED),
        ("Platelets", "2.5", "lakhs/cumm", "1.5 - 4.5", 250.0, ParseStatus.VERIFIED),
        ("RBC", "4.8", "million/cumm", "4.5 - 5.9", 4.8, ParseStatus.VERIFIED),
        ("WBC", "7.5", "10^3/uL", "4.0 - 11.0", 7.5, ParseStatus.VERIFIED),
        ("WBC", "7500", "10^3/uL", "4.0 - 11.0", 7500.0, ParseStatus.NEEDS_REVIEW),
        (
            "Hemoglobin",
            "14.2",
            "unknown_u",
            "13.0 - 17.0",
            None,
            ParseStatus.NEEDS_REVIEW,
        ),
    ],
)
def test_canonical_unit_scaling_and_plausibility(
    name: str,
    value: str,
    unit: str,
    ref_range: str,
    expected_canonical: float | None,
    expected_status: ParseStatus,
) -> None:
    """Canonical scaling converts exact unit identities and drives plausibility."""
    catalog = load_catalog()
    result = build_parsed_result(
        _make_candidate(name=name, value=value, unit=unit, ref_range=ref_range),
        catalog,
    )
    assert result.value_canonical == expected_canonical
    assert result.parse_status == expected_status
