"""Tests for services.report_parser and end-to-end ingestion + parsing."""

from pathlib import Path

from config.settings import Settings
from services.ingestion import ingest_report
from services.report_parser import parse_report
from services.result_schemas import (
    REASON_CONFLICTING_DUPLICATE,
    REASON_MISSING_UNIT,
    REASON_QUALIFIED_VALUE,
    REASON_UNMAPPED_TEST_NAME,
    REASON_UNPARSEABLE_RANGE,
    ExtractionMethod,
    ParseStatus,
    RangeType,
    RawResultCandidate,
    ResultStatus,
    SourceInfo,
)
from services.result_validator import build_parsed_result
from services.schemas import IngestedReport, RawTableRow, ReportMetadata
from services.test_catalog import load_catalog


def test_immutable_range_preserves_each_results_own_bounds() -> None:
    """Same value 11.5 is LOW against 12-16 and NORMAL against 11-15."""
    catalog = load_catalog()
    first = build_parsed_result(
        RawResultCandidate(
            name_text="Hemoglobin",
            value_text="11.5",
            unit_text="g/dL",
            range_text="12-16",
            source=SourceInfo(
                page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=""
            ),
        ),
        catalog,
    )
    second = build_parsed_result(
        RawResultCandidate(
            name_text="Hemoglobin",
            value_text="11.5",
            unit_text="g/dL",
            range_text="11-15",
            source=SourceInfo(
                page_number=1, position=2, method=ExtractionMethod.TABLE, raw_text=""
            ),
        ),
        catalog,
    )
    assert first.status == ResultStatus.LOW
    assert first.reference.original_text == "12-16"
    assert second.status == ResultStatus.NORMAL
    assert second.reference.original_text == "11-15"


def test_duplicate_handling_collapses_identical_and_flags_conflicting() -> None:
    """Identical duplicates collapse; conflicting duplicates flag both."""
    identical_ingested = IngestedReport(
        file_name="dup.pdf",
        file_hash="abc",
        page_texts=["page 1"],
        raw_rows=[
            RawTableRow(
                page_number=1, row_index=1, cells=["Hb", "14.0", "g/dL", "13-17"]
            ),
            RawTableRow(
                page_number=1,
                row_index=2,
                cells=["Hemoglobin", "14.0", "g/dL", "13-17"],
            ),
        ],
        metadata=ReportMetadata(report_date=None, lab_name=None, page_count=1),
    )
    collapsed = parse_report(identical_ingested)
    assert len(collapsed.results) == 1

    conflicting_ingested = IngestedReport(
        file_name="conflict.pdf",
        file_hash="def",
        page_texts=["page 1"],
        raw_rows=[
            RawTableRow(
                page_number=1, row_index=1, cells=["Hb", "14.0", "g/dL", "13-17"]
            ),
            RawTableRow(
                page_number=1,
                row_index=2,
                cells=["Hemoglobin", "12.0", "g/dL", "13-17"],
            ),
        ],
        metadata=ReportMetadata(report_date=None, lab_name=None, page_count=1),
    )
    conflicted = parse_report(conflicting_ingested)
    assert len(conflicted.results) == 2
    for item in conflicted.results:
        assert item.parse_status == ParseStatus.NEEDS_REVIEW
        assert REASON_CONFLICTING_DUPLICATE in item.review_reasons


def test_end_to_end_gridded_report(synthetic_report_pdf: Path) -> None:
    """Gridded fixture parses all 4 rows as VERIFIED with zero unparsed rows."""
    outcome = parse_report(ingest_report(synthetic_report_pdf, Settings()))
    assert outcome.unparsed_rows == []
    assert [r.test_id for r in outcome.results] == [
        "CBC_HEMOGLOBIN",
        "GLUCOSE_FASTING",
        "CHOLESTEROL_TOTAL",
        "TSH",
    ]
    assert [r.value for r in outcome.results] == [14.2, 95.0, 182.0, 2.1]
    assert all(r.status == ResultStatus.NORMAL for r in outcome.results)
    assert all(r.parse_status == ParseStatus.VERIFIED for r in outcome.results)


def test_end_to_end_borderless_report(borderless_report_pdf: Path) -> None:
    """Borderless fixture falls back to text-line parser and parses all 4 rows."""
    outcome = parse_report(ingest_report(borderless_report_pdf, Settings()))
    assert [r.test_id for r in outcome.results] == [
        "CBC_HEMOGLOBIN",
        "CHOLESTEROL_TOTAL",
        "GLUCOSE_FASTING",
        "TSH",
    ]
    assert outcome.results[0].status == ResultStatus.LOW
    assert outcome.results[0].lab_flag == "L"
    assert outcome.results[1].reference.range_type == RangeType.UPPER_ONLY
    assert all(r.parse_status == ParseStatus.VERIFIED for r in outcome.results)


def test_end_to_end_mixed_report(mixed_report_pdf: Path) -> None:
    """Mixed fixture preserves every row with exact statuses and reason codes."""
    outcome = parse_report(ingest_report(mixed_report_pdf, Settings()))
    assert outcome.unparsed_rows == []
    assert len(outcome.results) == 6

    hb, unknown, glucose, ldl, tsh, chol = outcome.results
    assert hb.parse_status == ParseStatus.VERIFIED
    assert hb.status == ResultStatus.NORMAL

    assert unknown.parse_status == ParseStatus.NEEDS_REVIEW
    assert unknown.review_reasons == [REASON_UNMAPPED_TEST_NAME]

    assert glucose.parse_status == ParseStatus.NEEDS_REVIEW
    assert glucose.review_reasons == [REASON_MISSING_UNIT]

    assert ldl.parse_status == ParseStatus.NEEDS_REVIEW
    assert ldl.review_reasons == [REASON_UNPARSEABLE_RANGE]
    assert ldl.status == ResultStatus.UNKNOWN

    assert tsh.parse_status == ParseStatus.NEEDS_REVIEW
    assert tsh.review_reasons == [REASON_QUALIFIED_VALUE]
    assert tsh.value is None

    assert chol.parse_status == ParseStatus.VERIFIED
    assert chol.status == ResultStatus.HIGH
    assert chol.lab_flag == "H"
