"""Phase 6J-D tests: CBC cross-test/percentage grounding fixes and patient-oriented explanations."""

import datetime
from pathlib import Path

import pytest

from agents import explanation_agent
from agents.explanation_context import build_explanation_context
from agents.explanation_schemas import ExplanationFinding, ExplanationResponse
from agents.narrative_claim_validator import validate_explanation_claims
from agents.narrative_validation_schemas import ValidationStatus, WarningCategory
from agents.report_explanation_service import generate_report_explanation
from config.settings import Settings
from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.result_schemas import (
    ExtractionMethod,
    ParseOutcome,
    ParseStatus,
    ParsedRange,
    ParsedResult,
    RangeType,
    ResultStatus,
    SourceInfo,
)
from services.schemas import IngestedReport, ReportMetadata


def _pr(
    test_id: str,
    name: str,
    val: float,
    unit: str,
    unit_norm: str,
    low: float | None,
    high: float | None,
    status: ResultStatus,
) -> ParsedResult:
    ref = (
        ParsedRange(
            original_text=f"{low}-{high}",
            range_type=RangeType.TWO_SIDED,
            low=low,
            high=high,
        )
        if low is not None and high is not None
        else ParsedRange(original_text="", range_type=RangeType.MISSING)
    )
    return ParsedResult(
        original_name=name,
        test_id=test_id,
        canonical_name=name,
        value=val,
        value_text=str(val),
        unit=unit,
        unit_normalized=unit_norm,
        value_canonical=val,
        reference=ref,
        ref_low_canonical=low,
        ref_high_canonical=high,
        status=status,
        parse_status=ParseStatus.VERIFIED,
        source=SourceInfo(
            page_number=1,
            position=1,
            method=ExtractionMethod.TEXT_LINE,
            raw_text=name,
        ),
    )


def _seed_cbc_report(repo: ReportRepository) -> int:
    ing = IngestedReport(
        file_name="cbc.pdf",
        file_hash="h_cbc",
        page_texts=["CBC"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )
    out = ParseOutcome(
        results=[
            _pr("CBC_RBC", "RBC Count", 4.8, "10^6/uL", "10^6/ul", 4.5, 5.9, ResultStatus.NORMAL),
            _pr("CBC_HEMATOCRIT", "Hematocrit (PCV)", 44.0, "%", "%", 40.0, 50.0, ResultStatus.NORMAL),
            _pr("CBC_NEUTROPHILS_PCT", "Neutrophils %", 65.0, "%", "%", 40.0, 70.0, ResultStatus.NORMAL),
            _pr("CBC_LYMPHOCYTES_PCT", "Lymphocytes %", 28.0, "%", "%", 20.0, 40.0, ResultStatus.NORMAL),
            _pr("CBC_EOSINOPHILS_PCT", "Eosinophils %", 1.0, "%", "%", 1.0, 6.0, ResultStatus.NORMAL),
            _pr("CBC_MONOCYTES_PCT", "Monocytes %", 6.0, "%", "%", 2.0, 10.0, ResultStatus.NORMAL),
            _pr("CBC_BASOPHILS_PCT", "Basophils %", 0.0, "%", "%", 0.0, 2.0, ResultStatus.NORMAL),
        ],
        unparsed_rows=[],
    )
    rid = repo.save_report("u1", ing, out, datetime.date(2026, 1, 10), DateSource.USER_CONFIRMED)
    rebuild_user_memory(repo, "u1")
    return rid


def test_cbc_10_6_ul_and_percent_units_pass_with_zero_warnings(tmp_path: Path) -> None:
    """Valid 10^6/uL and %-unit CBC narratives produce zero false-positive warnings."""
    repo = ReportRepository(tmp_path / "cbc.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    _seed_cbc_report(repo)
    ctx = build_explanation_context(repo, "u1")

    valid = ExplanationResponse(
        findings=[
            ExplanationFinding(test_id="CBC_RBC", narrative="RBC Count was 4.8 10^6/uL on 2026-01-10."),
            ExplanationFinding(test_id="CBC_HEMATOCRIT", narrative="Hematocrit (PCV) was 44.0% on 2026-01-10."),
            ExplanationFinding(test_id="CBC_NEUTROPHILS_PCT", narrative="Neutrophils % was 65.0% on 2026-01-10."),
            ExplanationFinding(test_id="CBC_LYMPHOCYTES_PCT", narrative="Lymphocytes % was 28.0% on 2026-01-10."),
            ExplanationFinding(test_id="CBC_EOSINOPHILS_PCT", narrative="Eosinophils % was 1.0% on 2026-01-10."),
            ExplanationFinding(test_id="CBC_MONOCYTES_PCT", narrative="Monocytes % was 6.0% on 2026-01-10."),
            ExplanationFinding(test_id="CBC_BASOPHILS_PCT", narrative="Basophils % was 0.0% on 2026-01-10."),
        ]
    )
    res = validate_explanation_claims(valid, ctx)
    assert res.status == ValidationStatus.VALID
    assert res.is_valid is True
    assert res.issues == []


def test_cross_test_value_6_unit_ul_and_fake_percent_change_still_blocked(
    tmp_path: Path,
) -> None:
    """Cross-test value 6, wrong unit /uL, and fake % change cues are strictly blocked."""
    repo = ReportRepository(tmp_path / "cbc_bad.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    _seed_cbc_report(repo)
    ctx = build_explanation_context(repo, "u1")

    bad = ExplanationResponse(
        findings=[
            ExplanationFinding(
                test_id="CBC_RBC",
                narrative="RBC Count was 6 /uL and 10.",
            ),
            ExplanationFinding(
                test_id="CBC_NEUTROPHILS_PCT",
                narrative="Neutrophils % increased by 65.0%.",
            ),
        ]
    )
    res = validate_explanation_claims(bad, ctx)
    assert res.is_valid is False
    assert res.requires_retry is True
    cats = {i.warning_category for i in res.issues}
    assert WarningCategory.TEST_IDENTITY_MISMATCH in cats
    assert WarningCategory.UNIT_MISMATCH in cats
    assert WarningCategory.AMBIGUOUS_VALUE in cats
    assert WarningCategory.HISTORICAL_COMPARISON_MISMATCH in cats


def test_patient_oriented_abnormal_sections_and_safe_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HIGH/LOW findings get patient sections; unsafe LLM triggers safe non-speculative fallback."""
    repo = ReportRepository(tmp_path / "med.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ing = IngestedReport(
        file_name="med.pdf",
        file_hash="h_med",
        page_texts=["Report"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )
    out = ParseOutcome(
        results=[
            _pr("CBC_RDW_SD", "RDW-SD", 50.2, "fL", "fl", 39.0, 46.0, ResultStatus.HIGH),
            _pr("CBC_HEMOGLOBIN", "Hemoglobin", 11.5, "g/dL", "g/dl", 13.0, 17.0, ResultStatus.LOW),
            _pr("LIPID_TOTAL_CHOLESTEROL", "Total Cholesterol", 195.0, "mg/dL", "mg/dl", None, None, ResultStatus.UNKNOWN),
        ],
        unparsed_rows=[],
    )
    r1 = repo.save_report("u1", ing, out, datetime.date(2026, 1, 10), DateSource.USER_CONFIRMED)
    settings = Settings(_env_file=None, groq_api_key="test-key-not-used")

    # 1. Valid LLM response produces full patient-oriented sections.
    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_RDW_SD", "narrative": "RDW-SD was 50.2 fL on 2026-01-10 (reference range 39.0 - 46.0 fL)."},
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Hemoglobin was 11.5 g/dL on 2026-01-10 (reference range 13.0 - 17.0 g/dL)."},
                {"test_id": "LIPID_TOTAL_CHOLESTEROL", "narrative": "Total Cholesterol was 195.0 mg/dL on 2026-01-10; no reference range was provided."},
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    ok = generate_report_explanation(repo, "u1", r1, settings=settings)
    sr = ok.structured_response
    assert len(sr.abnormal_findings) == 2
    assert sr.abnormal_findings[0].what_it_measures != ""
    assert sr.abnormal_findings[0].precautions_before_doctor != []
    assert sr.abnormal_findings[0].questions_for_doctor != []
    assert sr.related_findings_note != ""
    assert any("UNKNOWN" in x for x in sr.patient_limitations)
    assert sr.doctor_discussion_points != []

    # 2. Unsafe LLM response (diagnosis + medication) -> deterministic fallback without invented precautions.
    async def unsafe_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_RDW_SD", "narrative": "You have anemia. Take metformin 500mg."},
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "You have anemia."},
                {"test_id": "LIPID_TOTAL_CHOLESTEROL", "narrative": "Within normal range."},
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", unsafe_runner)
    ing2 = ing.model_copy(update={"file_hash": "h_med2"})
    r2 = repo.save_report("u1", ing2, out, datetime.date(2026, 2, 10), DateSource.USER_CONFIRMED)
    fb = generate_report_explanation(repo, "u1", r2, settings=settings)
    assert fb.stored_note.source == "DETERMINISTIC_FALLBACK"
    assert "Detailed AI interpretation could not be generated" in fb.structured_response.conclusion
    assert fb.structured_response.abnormal_findings[0].precautions_before_doctor
    assert "metformin" not in fb.stored_note.summary_text.lower()
    assert "you have anemia" not in fb.stored_note.summary_text.lower()
