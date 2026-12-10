"""Phase 6J-A regression tests: report-scoped verified result retrieval and RDW-SD H."""

import datetime
from pathlib import Path

import pytest

from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.errors import ReportNotFoundError
from services.report_parser import parse_report
from services.result_schemas import (
    ExtractionMethod,
    ParsedRange,
    ParsedResult,
    ParseOutcome,
    ParseStatus,
    RangeType,
    ResultStatus,
    SourceInfo,
)
from services.schemas import IngestedReport, ReportMetadata


def _ingest_text(file_hash: str, text: str) -> IngestedReport:
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=[text],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )


def test_rdw_sd_h_single_observation_persisted_and_retrieved_without_profile(
    tmp_path: Path,
) -> None:
    """RDW-SD H (50.2 fl, 39.0-46.0, HIGH) is verified, persisted, and retrieved cleanly."""
    repo = ReportRepository(tmp_path / "rdw.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ingested = _ingest_text(
        "h_rdw",
        "Report Date: 10/01/2026\nRDW-SD H 50.2 fl 39.0-46.0\n",
    )
    outcome = parse_report(ingested)
    assert len(outcome.results) == 1
    parsed = outcome.results[0]
    assert parsed.test_id == "CBC_RDW_SD"
    assert parsed.parse_status == ParseStatus.VERIFIED
    assert parsed.status == ResultStatus.HIGH
    assert parsed.unit_normalized == "fL"
    assert parsed.value_canonical == 50.2

    report_id = repo.save_report(
        "u1", ingested, outcome, datetime.date(2026, 1, 10), DateSource.USER_CONFIRMED
    )
    # Intentionally do NOT require a test profile (single observation, no rebuild).
    assert repo.get_test_profile("u1", "CBC_RDW_SD") is None

    verified = repo.get_verified_results_for_report("u1", report_id)
    assert len(verified) == 1
    res = verified[0]
    assert res.test_id == "CBC_RDW_SD"
    assert res.value == 50.2
    assert res.unit == "fl"
    assert res.unit_normalized == "fL"
    assert res.ref_low == 39.0
    assert res.ref_high == 46.0
    assert res.status == ResultStatus.HIGH

    # Cross-user retrieval is blocked.
    with pytest.raises(ReportNotFoundError):
        repo.get_verified_results_for_report("u2", report_id)


def test_trailing_flag_stripping_works_generally_for_other_tests(
    tmp_path: Path,
) -> None:
    """Trailing inline flags like 'Hemoglobin L' map cleanly without hardcoding."""
    repo = ReportRepository(tmp_path / "general_flag.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ingested = _ingest_text(
        "h_hb_l",
        "Report Date: 10/01/2026\nHemoglobin L 11.2 g/dL 13.0-17.0\n",
    )
    outcome = parse_report(ingested)
    assert len(outcome.results) == 1
    assert outcome.results[0].test_id == "CBC_HEMOGLOBIN"
    assert outcome.results[0].parse_status == ParseStatus.VERIFIED
    assert outcome.results[0].status == ResultStatus.LOW

    rid = repo.save_report(
        "u1", ingested, outcome, datetime.date(2026, 1, 10), DateSource.USER_CONFIRMED
    )
    verified = repo.get_verified_results_for_report("u1", rid)
    assert len(verified) == 1
    assert verified[0].test_id == "CBC_HEMOGLOBIN"


def test_report_retrieval_handles_unknown_excluded_deleted_multiple_and_empty(
    tmp_path: Path,
) -> None:
    """Verified retrieval respects exclusions/deletions and retains UNKNOWN-status results."""
    repo = ReportRepository(tmp_path / "multi.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ing1 = _ingest_text("h1", "Report 1")
    out1 = ParseOutcome(
        results=[
            ParsedResult(
                original_name="Hemoglobin",
                test_id="CBC_HEMOGLOBIN",
                canonical_name="Hemoglobin",
                value=14.0,
                value_text="14.0",
                unit="g/dL",
                unit_normalized="g/dL",
                value_canonical=14.0,
                reference=ParsedRange(
                    original_text="13.0-17.0",
                    range_type=RangeType.TWO_SIDED,
                    low=13.0,
                    high=17.0,
                ),
                ref_low_canonical=13.0,
                ref_high_canonical=17.0,
                status=ResultStatus.NORMAL,
                parse_status=ParseStatus.VERIFIED,
                source=SourceInfo(
                    page_number=1,
                    position=1,
                    method=ExtractionMethod.TEXT_LINE,
                    raw_text="hb",
                ),
            ),
            ParsedResult(
                original_name="Total Cholesterol",
                test_id="LIPID_TOTAL_CHOLESTEROL",
                canonical_name="Total Cholesterol",
                value=195.0,
                value_text="195.0",
                unit="mg/dL",
                unit_normalized="mg/dL",
                value_canonical=195.0,
                reference=ParsedRange(original_text="", range_type=RangeType.MISSING),
                status=ResultStatus.UNKNOWN,
                parse_status=ParseStatus.VERIFIED,
                source=SourceInfo(
                    page_number=1,
                    position=2,
                    method=ExtractionMethod.TEXT_LINE,
                    raw_text="chol",
                ),
            ),
            ParsedResult(
                original_name="UnmappedTest",
                test_id=None,
                canonical_name=None,
                value=5.0,
                value_text="5.0",
                unit="u",
                unit_normalized=None,
                value_canonical=None,
                reference=ParsedRange(original_text="", range_type=RangeType.MISSING),
                status=ResultStatus.UNKNOWN,
                parse_status=ParseStatus.NEEDS_REVIEW,
                review_reasons=["unmapped_test_name"],
                source=SourceInfo(
                    page_number=1,
                    position=3,
                    method=ExtractionMethod.TEXT_LINE,
                    raw_text="unm",
                ),
            ),
        ],
        unparsed_rows=[],
    )
    r1 = repo.save_report(
        "u1", ing1, out1, datetime.date(2026, 1, 10), DateSource.USER_CONFIRMED
    )
    rebuild_user_memory(repo, "u1")

    # Cholesterol has UNKNOWN status -> no profile, yet still VERIFIED and retrieved!
    assert repo.get_test_profile("u1", "LIPID_TOTAL_CHOLESTEROL") is None
    verified = repo.get_verified_results_for_report("u1", r1)
    ids = {r.test_id for r in verified}
    assert ids == {"CBC_HEMOGLOBIN", "LIPID_TOTAL_CHOLESTEROL"}
    chol = next(r for r in verified if r.test_id == "LIPID_TOTAL_CHOLESTEROL")
    assert chol.status == ResultStatus.UNKNOWN

    # Empty report returns [].
    r_empty = repo.save_report(
        "u1",
        _ingest_text("h_empty", "Empty report"),
        ParseOutcome(results=[], unparsed_rows=[]),
        datetime.date(2026, 1, 12),
        DateSource.USER_CONFIRMED,
    )
    assert repo.get_verified_results_for_report("u1", r_empty) == []

    # Excluded report returns [] unless include_excluded=True.
    repo.set_report_excluded(r1, True)
    assert repo.get_verified_results_for_report("u1", r1) == []
    assert (
        len(repo.get_verified_results_for_report("u1", r1, include_excluded=True)) == 2
    )

    # Deleted report raises ReportNotFoundError.
    repo.delete_report(r1)
    with pytest.raises(ReportNotFoundError):
        repo.get_verified_results_for_report("u1", r1)
