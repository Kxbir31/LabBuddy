"""Tests for services.coverage_check."""

from services.coverage_check import find_possibly_missed_tests
from services.result_schemas import (
    ExtractionMethod,
    ParseStatus,
    ParsedRange,
    ParsedResult,
    RangeType,
    ResultStatus,
    SourceInfo,
)
from services.test_catalog import load_catalog


def _parsed(test_id: str) -> ParsedResult:
    """Build a minimal ParsedResult for coverage-check tests."""
    return ParsedResult(
        original_name=test_id,
        test_id=test_id,
        canonical_name=test_id,
        value=10.0,
        value_text="10.0",
        unit="%",
        unit_normalized="%",
        reference=ParsedRange(range_type=RangeType.MISSING, original_text=""),
        status=ResultStatus.UNKNOWN,
        parse_status=ParseStatus.VERIFIED,
        source=SourceInfo(
            page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=""
        ),
    )


def test_find_possibly_missed_tests_detects_unparsed_mention() -> None:
    """Mentions in page text with no parsed result produce a MissedTestHint."""
    catalog = load_catalog()
    pages = ["Hemoglobin 14.2 g/dL\nFerritin 45 ng/mL"]
    hints = find_possibly_missed_tests(pages, [_parsed("CBC_HEMOGLOBIN")], catalog)
    assert any("FERRITIN" in hint.candidate_test_ids for hint in hints)


def test_find_possibly_missed_tests_longer_alias_claims_substring() -> None:
    """'blood urea nitrogen' mapped to BUN does not emit a hint for 'urea'."""
    catalog = load_catalog()
    pages = ["Blood Urea Nitrogen 14 mg/dL"]
    hints = find_possibly_missed_tests(pages, [_parsed("BUN")], catalog)
    assert hints == []


def test_find_possibly_missed_tests_shared_differential_alias_no_hint() -> None:
    """When Neutrophils % is parsed, shared alias 'neutrophils' emits no hint."""
    catalog = load_catalog()
    pages = ["Neutrophils 55 %"]
    hints = find_possibly_missed_tests(
        pages, [_parsed("CBC_NEUTROPHILS_PCT")], catalog
    )
    assert hints == []
