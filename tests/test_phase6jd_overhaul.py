"""Phase 6J-D overhaul tests: false-positive fixes, medical knowledge, and patient-centred explanations."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from unittest.mock import patch

from agents.explanation_agent import serialize_explanation_context
from agents.explanation_pipeline import ExplanationPipelineResult, GenerationSource
from agents.explanation_schemas import (
    ExplanationFinding,
    ExplanationResponse,
    ReportExplanationContext,
)
from agents.medical_knowledge import (
    get_medical_knowledge,
    load_medical_knowledge,
    missing_knowledge_notice,
)
from agents.narrative_claim_validator import validate_explanation_claims
from agents.narrative_validation_schemas import ValidationStatus
from agents.report_explanation_service import (
    build_report_analysis_context,
    format_report_summary_text,
    generate_report_explanation,
)
from database.models import DateSource
from database.repository import ReportRepository
from services.report_parser import parse_report
from services.schemas import IngestedReport, ReportMetadata


def _make_11_test_cbc_context(tmp_path: Path) -> ReportExplanationContext:
    """Create the 11-test CBC context with RDW-SD HIGH and 10 NORMAL tests."""
    repo = ReportRepository(tmp_path / "cbc_11.db")
    repo.create_user("test_user", "tu@example.com", "Test User", "hash")
    ing = IngestedReport(
        file_name="cbc_11.pdf",
        file_hash="sha_cbc_11",
        page_texts=[
            "Report Date: 15/03/2026\n"
            "RDW-SD H 50.2 fl 39.0 - 46.0\n"
            "Hemoglobin 14.5 g/dL 13.0 - 17.0\n"
            "RBC Count 4.8 10^6/uL 4.5 - 5.9\n"
            "Hematocrit 44.0 % 41 - 53\n"
            "MCV 91.0 fL 80.0 - 100.0\n"
            "MCH 30.2 pg 27.0 - 33.0\n"
            "MCHC 33.0 g/dL 32.0 - 36.0\n"
            "Total WBC Count 6.8 10^3/uL 4.0 - 11.0\n"
            "Neutrophils % 60.0 % 40 - 75\n"
            "Lymphocytes % 30.0 % 20 - 45\n"
            "Platelet Count 250 10^3/uL 150 - 450\n"
        ],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=None, lab_name="Reference Lab", page_count=1
        ),
    )
    parsed = parse_report(ing)
    report_id = repo.save_report(
        "test_user",
        ing,
        parsed,
        datetime.date(2026, 3, 15),
        DateSource.USER_CONFIRMED,
    )
    analysis_ctx = build_report_analysis_context(repo, "test_user", report_id)
    assert len(analysis_ctx.current_findings) == 11
    return ReportExplanationContext(
        user_id="test_user", tests=analysis_ctx.test_contexts
    )


def test_percent_reference_range_and_threshold_comparison_no_false_positives(
    tmp_path: Path,
) -> None:
    """41% - 53% reference ranges and 'higher than the reference range' validate cleanly."""
    ctx = _make_11_test_cbc_context(tmp_path)
    narratives = {
        "CBC_RDW_SD": (
            "RDW-SD is 50.2 fl, which is higher than the reference range of 39.0 - 46.0 fl "
            "and higher than the upper limit of 46.0 fl (HIGH)."
        ),
        "CBC_HEMATOCRIT": (
            "Hematocrit (PCV) is 44.0%, which is within the reference range of 41% - 53% "
            "(between 41% and 53%, NORMAL)."
        ),
    }
    findings = [
        ExplanationFinding(
            test_id=t.test_id,
            narrative=narratives.get(
                t.test_id,
                f"{t.display_name} is {t.observations[-1].value} {t.observations[-1].unit} (NORMAL).",
            ),
        )
        for t in ctx.tests
    ]

    validation = validate_explanation_claims(
        ExplanationResponse(findings=findings), ctx
    )
    assert validation.status == ValidationStatus.VALID, validation.issues
    assert validation.issues == []


def test_longitudinal_and_cross_test_hallucinations_still_blocked(
    tmp_path: Path,
) -> None:
    """Real longitudinal hallucinations and cross-test number transfers remain INVALID."""
    ctx = _make_11_test_cbc_context(tmp_path)
    bad_findings = [
        ExplanationFinding(
            test_id=t.test_id,
            narrative=(
                "RDW-SD is 50.2 fl and has increased compared with your previous report, "
                "also showing 44.0%."
                if t.test_id == "CBC_RDW_SD"
                else f"{t.display_name} is NORMAL."
            ),
        )
        for t in ctx.tests
    ]
    validation = validate_explanation_claims(
        ExplanationResponse(findings=bad_findings), ctx
    )
    assert validation.status == ValidationStatus.INVALID
    assert any(
        "longitudinal" in issue.message.lower() or "44.0" in issue.message
        for issue in validation.issues
    )


def test_medical_knowledge_layer_and_prompt_injection(tmp_path: Path) -> None:
    """Medical knowledge entries load with sources and inject into serialized prompt."""
    catalog = load_medical_knowledge()
    assert "CBC_RDW_SD" in catalog
    rdw = get_medical_knowledge("CBC_RDW_SD")
    assert rdw is not None
    assert rdw.sources
    assert rdw.common_high_explanations
    assert rdw.doctor_questions
    assert get_medical_knowledge("NON_EXISTENT_TEST") is None
    assert "not yet available" in missing_knowledge_notice("Custom Marker")

    ctx = _make_11_test_cbc_context(tmp_path)
    serialized = serialize_explanation_context(ctx)
    parsed = json.loads(serialized)
    assert "curated_medical_knowledge" in parsed
    assert "CBC_RDW_SD" in parsed["curated_medical_knowledge"]


def test_deterministic_fallback_enriched_and_no_raw_warnings_in_patient_ui(
    tmp_path: Path,
) -> None:
    """Fallback uses curated knowledge, formats rich sections, and hides raw validator strings."""
    repo = ReportRepository(tmp_path / "labbuddy_6jd.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("test_user", "tu@example.com", "Test User", "hash")
    ing = IngestedReport(
        file_name="cbc_rdw_sd.pdf",
        file_hash="sha_6jd_1",
        page_texts=[
            "Report Date: 15/03/2026\n"
            "RDW-SD H 50.2 fl 39.0 - 46.0\n"
            "Hematocrit (PCV) 44.0 % 41% - 53%\n"
            "Hemoglobin 14.5 g/dL 13.0 - 17.0\n"
        ],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=None, lab_name="Reference Lab", page_count=1
        ),
    )
    parsed = parse_report(ing)
    report_id = repo.save_report(
        "user_6jd",
        ing,
        parsed,
        datetime.date(2026, 3, 15),
        DateSource.USER_CONFIRMED,
    )

    fallback_pipeline = ExplanationPipelineResult(
        response=ExplanationResponse(
            findings=[
                ExplanationFinding(
                    test_id="CBC_RDW_SD",
                    narrative="RDW-SD measured 50.2 fl (reference 39.0 - 46.0, HIGH).",
                ),
                ExplanationFinding(
                    test_id="CBC_HEMATOCRIT",
                    narrative="Hematocrit (PCV) measured 44.0 % (NORMAL).",
                ),
                ExplanationFinding(
                    test_id="CBC_HEMOGLOBIN",
                    narrative="Hemoglobin measured 14.5 g/dL (NORMAL).",
                ),
            ]
        ),
        source=GenerationSource.DETERMINISTIC_FALLBACK,
        retried=True,
    )

    with patch(
        "agents.report_explanation_service.run_explanation_pipeline",
        return_value=fallback_pipeline,
    ):
        outcome = generate_report_explanation(repo, "user_6jd", report_id)

    structured = outcome.structured_response
    assert len(structured.abnormal_findings) == 1
    rdw = structured.abnormal_findings[0]
    assert "anisocytosis" in rdw.what_it_measures.lower()
    assert len(rdw.possible_indications) >= 2
    assert rdw.questions_for_doctor
    assert "Hemoglobin" in structured.related_findings_note
    assert any(
        "deterministic mode" in note.lower() for note in structured.patient_limitations
    )
    assert not any("Percentage" in note for note in structured.patient_limitations)

    summary = format_report_summary_text(outcome.context, structured)
    assert "What it measures:" in summary
    assert "Common general explanations:" in summary
    assert "Questions for your doctor:" in summary

    app_js = Path("app/static/app.js").read_text(encoding="utf-8")
    assert "patient_limitations" in app_js
    assert "Deterministic Reference Summary" in app_js
