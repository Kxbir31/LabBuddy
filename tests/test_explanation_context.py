"""Tests for Phase 5A explanation schemas and Python context builder."""

import datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from agents.explanation_context import build_explanation_context
from agents.explanation_schemas import ExplanationFinding, ExplanationResponse
from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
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


def _ingested(file_hash: str, lab_name: str = "City Lab") -> IngestedReport:
    """Create a synthetic IngestedReport for explanation context tests."""
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["page 1"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name=lab_name, page_count=1),
    )


def _result(
    test_id: str = "CBC_HEMOGLOBIN",
    original_name: str = "Hemoglobin",
    value: float = 14.0,
    unit: str = "g/dL",
    ref_low: float = 12.0,
    ref_high: float = 16.0,
    status: ResultStatus = ResultStatus.NORMAL,
    parse_status: ParseStatus = ParseStatus.VERIFIED,
) -> ParsedResult:
    """Create a synthetic ParsedResult for explanation context tests."""
    return ParsedResult(
        original_name=original_name,
        test_id=test_id,
        canonical_name="Hemoglobin",
        value=value,
        value_text=str(value),
        unit=unit,
        unit_normalized="g/dL",
        value_canonical=value,
        reference=ParsedRange(
            low=ref_low,
            high=ref_high,
            low_inclusive=True,
            high_inclusive=True,
            range_type=RangeType.TWO_SIDED,
            original_text=f"{ref_low} - {ref_high}",
        ),
        ref_low_canonical=ref_low,
        ref_high_canonical=ref_high,
        status=status,
        lab_flag="",
        is_lab_critical=False,
        parse_status=parse_status,
        review_reasons=[] if parse_status == ParseStatus.VERIFIED else ["missing_unit"],
        source=SourceInfo(
            page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text="Hb"
        ),
    )


def test_explanation_response_rejects_blank_narrative_and_test_id() -> None:
    """ExplanationResponse accepts valid findings and rejects empty narratives."""
    valid = ExplanationResponse(
        findings=[
            ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative="Within range.")
        ]
    )
    assert len(valid.findings) == 1

    with pytest.raises(ValidationError):
        ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative="")
    with pytest.raises(ValidationError):
        ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative="   ")
    with pytest.raises(ValidationError):
        ExplanationFinding(test_id=" ", narrative="Valid narrative.")


@pytest.mark.parametrize(
    "extra_field",
    [
        {"value": 14.0},
        {"unit": "g/dL"},
        {"status": "NORMAL"},
        {"transition_label": "remained_normal"},
    ],
)
def test_explanation_finding_forbids_unexpected_fields(
    extra_field: dict[str, object],
) -> None:
    """ExplanationFinding rejects extra fields like values, units, statuses, or labels."""
    payload: dict[str, object] = {
        "test_id": "CBC_HEMOGLOBIN",
        "narrative": "Within range.",
        **extra_field,
    }
    with pytest.raises(ValidationError):
        ExplanationFinding.model_validate(payload)


def test_explanation_response_forbids_unexpected_fields() -> None:
    """ExplanationResponse rejects unexpected top-level fields."""
    with pytest.raises(ValidationError):
        ExplanationResponse.model_validate({"findings": [], "summary": "extra"})


def test_build_explanation_context_preserves_ranges_order_and_precomputed_values(
    tmp_path: Path,
) -> None:
    """Context preserves chronological order, historical ranges, and derived calculations."""
    repo = ReportRepository(tmp_path / "ctx.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    # Save later report first to verify chronological ordering by report_date.
    r_later = repo.save_report(
        "u1",
        _ingested("h2", "Apex Lab"),
        ParseOutcome(
            results=[
                _result(
                    original_name="Haemoglobin",
                    value=11.5,
                    ref_low=11.0,
                    ref_high=15.0,
                    status=ResultStatus.NORMAL,
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 3, 10),
        DateSource.USER_CONFIRMED,
    )
    r_earlier = repo.save_report(
        "u1",
        _ingested("h1", "City Lab"),
        ParseOutcome(
            results=[
                _result(
                    original_name="Hb",
                    value=11.5,
                    ref_low=12.0,
                    ref_high=16.0,
                    status=ResultStatus.LOW,
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")

    context = build_explanation_context(repo, "u1")
    assert context.user_id == "u1"
    assert len(context.tests) == 1

    hb = context.tests[0]
    assert hb.test_id == "CBC_HEMOGLOBIN"
    assert hb.display_name == "Hemoglobin"

    assert [o.report_id for o in hb.observations] == [r_earlier, r_later]
    assert [o.report_date for o in hb.observations] == [
        datetime.date(2026, 1, 10),
        datetime.date(2026, 3, 10),
    ]
    assert hb.observations[0].ref_original_text == "12.0 - 16.0"
    assert hb.observations[0].status == ResultStatus.LOW
    assert hb.observations[1].ref_original_text == "11.0 - 15.0"
    assert hb.observations[1].status == ResultStatus.NORMAL

    assert len(hb.transitions) == 1
    tr = hb.transitions[0]
    assert tr.label == "returned_to_normal"
    assert tr.range_differs is True
    assert tr.absolute_change == 0.0
    assert tr.percent_change == 0.0
    assert tr.previous_ref_original_text == "12.0 - 16.0"
    assert tr.current_ref_original_text == "11.0 - 15.0"

    assert hb.profile is not None
    assert hb.profile.times_seen == 2
    assert hb.profile.times_abnormal == 1
    assert hb.profile.streak_length == 0
    assert hb.profile.watch_state == "normal"


def test_build_explanation_context_excludes_unverified_and_excluded_reports(
    tmp_path: Path,
) -> None:
    """Excluded reports and NEEDS_REVIEW results do not enter the context."""
    repo = ReportRepository(tmp_path / "filter.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r1 = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_result(value=14.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    r_excluded = repo.save_report(
        "u1",
        _ingested("h2"),
        ParseOutcome(
            results=[_result(value=10.0, status=ResultStatus.LOW)], unparsed_rows=[]
        ),
        datetime.date(2026, 2, 10),
        DateSource.USER_CONFIRMED,
    )
    repo.save_report(
        "u1",
        _ingested("h3"),
        ParseOutcome(
            results=[
                _result(
                    value=99.0,
                    status=ResultStatus.HIGH,
                    parse_status=ParseStatus.NEEDS_REVIEW,
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 3, 10),
        DateSource.USER_CONFIRMED,
    )
    repo.set_report_excluded(r_excluded, True)
    rebuild_user_memory(repo, "u1")

    context = build_explanation_context(repo, "u1")
    assert len(context.tests) == 1
    assert [o.report_id for o in context.tests[0].observations] == [r1]
    assert context.tests[0].transitions == []


def test_build_explanation_context_handles_missing_transitions_and_profile(
    tmp_path: Path,
) -> None:
    """When derived memory has not been built, observations still load with empty transitions/None profile."""
    repo = ReportRepository(tmp_path / "no_derived.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_result(value=14.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )

    context = build_explanation_context(repo, "u1")
    assert len(context.tests) == 1
    assert len(context.tests[0].observations) == 1
    assert context.tests[0].transitions == []
    assert context.tests[0].profile is None


def test_build_explanation_context_deduplicates_test_ids_preserving_order(
    tmp_path: Path,
) -> None:
    """Duplicate test_ids are deduplicated while preserving input order."""
    repo = ReportRepository(tmp_path / "dedup_ids.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(
            results=[
                _result(test_id="CBC_HEMOGLOBIN", value=14.0),
                _result(
                    test_id="CBC_WBC",
                    original_name="WBC",
                    value=7.5,
                    unit="10^3/uL",
                    ref_low=4.0,
                    ref_high=11.0,
                ),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )

    context = build_explanation_context(
        repo, "u1", test_ids=["CBC_WBC", "CBC_HEMOGLOBIN", "CBC_WBC"]
    )
    assert [t.test_id for t in context.tests] == ["CBC_WBC", "CBC_HEMOGLOBIN"]


def test_build_explanation_context_preserves_distinct_canonical_units_per_observation(
    tmp_path: Path,
) -> None:
    """Observations with different unit_normalized values each keep their own unit."""
    repo = ReportRepository(tmp_path / "mixed_units.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    first = _result(value=100.0, unit="mg/dL", ref_low=70.0, ref_high=100.0)
    second = _result(value=5.5, unit="mmol/L", ref_low=3.9, ref_high=5.6).model_copy(
        update={"unit_normalized": "mmol/L"}
    )
    repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[first], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    repo.save_report(
        "u1",
        _ingested("h2"),
        ParseOutcome(results=[second], unparsed_rows=[]),
        datetime.date(2026, 2, 10),
        DateSource.USER_CONFIRMED,
    )

    context = build_explanation_context(repo, "u1")
    obs = context.tests[0].observations
    assert [(o.unit, o.unit_normalized) for o in obs] == [
        ("mg/dL", "g/dL"),
        ("mmol/L", "mmol/L"),
    ]
