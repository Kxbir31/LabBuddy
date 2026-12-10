"""Phase 6J-B tests: ReportAnalysisContext, ReportExplanationResponse, ADK service, idempotency, staleness, and APIs."""

import datetime
import io
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from agents import explanation_agent
from agents.explanation_schemas import ReportExplanationResponse
from agents.report_explanation_service import (
    EmptyReportContextError,
    ExcludedReportError,
    build_report_analysis_context,
    compute_report_context_fingerprint,
    generate_report_explanation,
    is_report_explanation_stale,
)
from app.config import AppSettings
from app.dependencies import get_ai_settings
from app.main import create_app
from config.settings import Settings
from database.models import DateSource, ReportExplanationCreate
from database.repository import ReportRepository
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


def _ingest(file_hash: str, text: str) -> IngestedReport:
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=[text],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )


def _build_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def test_context_construction_and_rdw_sd_h_and_eligibility_edge_cases(
    tmp_path: Path,
) -> None:
    """Context includes RDW-SD H & UNKNOWN/single-obs tests, rejects excluded/deleted/empty/cross-user."""
    repo = ReportRepository(tmp_path / "ctx.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ing = _ingest("h1", "Report Date: 10/01/2026\nRDW-SD H 50.2 fl 39.0-46.0\n")
    out = parse_report(ing)
    r1 = repo.save_report(
        "u1", ing, out, datetime.date(2026, 1, 10), DateSource.USER_CONFIRMED
    )

    ctx = build_report_analysis_context(repo, "u1", r1)
    assert ctx.report_id == r1
    assert ctx.report_label == "Lab Report 1"
    assert len(ctx.current_findings) == 1
    f = ctx.current_findings[0]
    assert f.test_id == "CBC_RDW_SD"
    assert f.measured_value == 50.2
    assert f.unit == "fl"
    assert f.normalized_unit == "fL"
    assert f.reference_range == "39.0-46.0"
    assert f.result_status == ResultStatus.HIGH

    # Cross-user access blocked.
    with pytest.raises(ReportNotFoundError):
        build_report_analysis_context(repo, "u2", r1)

    # Excluded report blocked.
    repo.set_report_excluded(r1, True)
    with pytest.raises(ExcludedReportError):
        build_report_analysis_context(repo, "u1", r1)
    repo.set_report_excluded(r1, False)

    # Empty report raises EmptyReportContextError.
    r_empty = repo.save_report(
        "u1",
        _ingest("h_empty", "Empty"),
        ParseOutcome(results=[], unparsed_rows=[]),
        datetime.date(2026, 1, 11),
        DateSource.USER_CONFIRMED,
    )
    with pytest.raises(EmptyReportContextError):
        build_report_analysis_context(repo, "u1", r_empty)

    # UNKNOWN-status verified result without profile is included.
    r_unk = repo.save_report(
        "u1",
        _ingest("h_unk", "Chol"),
        ParseOutcome(
            results=[
                ParsedResult(
                    original_name="Total Cholesterol",
                    test_id="LIPID_TOTAL_CHOLESTEROL",
                    canonical_name="Total Cholesterol",
                    value=195.0,
                    value_text="195.0",
                    unit="mg/dL",
                    unit_normalized="mg/dL",
                    value_canonical=195.0,
                    reference=ParsedRange(
                        original_text="", range_type=RangeType.MISSING
                    ),
                    status=ResultStatus.UNKNOWN,
                    parse_status=ParseStatus.VERIFIED,
                    source=SourceInfo(
                        page_number=1,
                        position=1,
                        method=ExtractionMethod.TEXT_LINE,
                        raw_text="chol",
                    ),
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 12),
        DateSource.USER_CONFIRMED,
    )
    ctx_unk = build_report_analysis_context(repo, "u1", r_unk)
    assert ctx_unk.current_findings[0].result_status == ResultStatus.UNKNOWN

    # Deleted report raises ReportNotFoundError.
    repo.delete_report(r1)
    with pytest.raises(ReportNotFoundError):
        build_report_analysis_context(repo, "u1", r1)


def test_strict_report_explanation_response_schema_forbids_extras_and_blanks() -> None:
    """ReportExplanationResponse enforces extra='forbid' and non-blank sections."""
    with pytest.raises(ValidationError):
        ReportExplanationResponse(
            overall_summary="   ",
            normal_findings_summary="Normal.",
            important_observations="None.",
            conclusion="Done.",
            disclaimer="Info only.",
        )
    with pytest.raises(ValidationError):
        ReportExplanationResponse(
            overall_summary="Summary.",
            normal_findings_summary="Normal.",
            important_observations="None.",
            conclusion="Done.",
            disclaimer="Info only.",
            unexpected_field="nope",  # type: ignore[call-arg]
        )


def test_generation_validation_retry_fallback_idempotency_and_staleness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests ADK generation, 1-retry cap, deterministic fallback, idempotency, and isolated staleness."""
    repo = ReportRepository(tmp_path / "service.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    settings = Settings(_env_file=None, groq_api_key="test-key-not-used")
    ing = _ingest("h1", "Report Date: 10/01/2026\nRDW-SD H 50.2 fl 39.0-46.0\n")
    r1 = repo.save_report(
        "u1",
        ing,
        parse_report(ing),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )

    # 1. Valid initial generation -> INITIAL_GENERATION.
    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_RDW_SD",
                    "narrative": "RDW-SD was 50.2 fL on 2026-01-10 (reference range 39.0 - 46.0 fL).",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    out1 = generate_report_explanation(repo, "u1", r1, settings=settings)
    assert out1.stored_note.source == "INITIAL_GENERATION"
    assert out1.structured_response.abnormal_findings[0].test_id == "CBC_RDW_SD"
    assert out1.structured_response.abnormal_findings[0].measured_value == 50.2

    # 2. Idempotent repeat call with unchanged context returns same note ID (no duplicate row).
    out1_dup = generate_report_explanation(repo, "u1", r1, settings=settings)
    assert out1_dup.stored_note.id == out1.stored_note.id
    assert len(repo.get_report_explanation_history("u1", r1)) == 1
    assert is_report_explanation_stale(repo, out1.stored_note) is False

    # 3. Unrelated test report (Hemoglobin only) does NOT invalidate RDW-SD report explanation!
    ing_unrelated = _ingest(
        "h_unrel", "Report Date: 15/01/2026\nHemoglobin 14.0 g/dL 13.0-17.0\n"
    )
    repo.save_report(
        "u1",
        ing_unrelated,
        parse_report(ing_unrelated),
        datetime.date(2026, 1, 15),
        DateSource.USER_CONFIRMED,
    )
    assert is_report_explanation_stale(repo, out1.stored_note) is False

    # 4. New RDW-SD report DOES make r1's explanation stale!
    ing_rdw2 = _ingest(
        "h_rdw2", "Report Date: 20/01/2026\nRDW-SD H 48.0 fl 39.0-46.0\n"
    )
    repo.save_report(
        "u1",
        ing_rdw2,
        parse_report(ing_rdw2),
        datetime.date(2026, 1, 20),
        DateSource.USER_CONFIRMED,
    )
    assert is_report_explanation_stale(repo, out1.stored_note) is True

    # 5. Cross-test contamination / unsafe diagnosis on both attempts -> max 1 retry -> DETERMINISTIC_FALLBACK.
    calls = {"n": 0}

    async def bad_runner(workflow: object, prompt: str) -> object:
        calls["n"] += 1
        return {
            "findings": [
                {
                    "test_id": "CBC_RDW_SD",
                    "narrative": "You have anemia; take metformin 500mg and hemoglobin is 14.0.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", bad_runner)
    out2 = generate_report_explanation(repo, "u1", r1, settings=settings)
    assert calls["n"] == 2
    assert out2.stored_note.source == "DETERMINISTIC_FALLBACK"
    assert len(repo.get_report_explanation_history("u1", r1)) == 2


def test_concurrent_report_explanation_persistence_is_idempotent(
    tmp_path: Path,
) -> None:
    """Two threads saving the same fingerprint concurrently produce exactly one row."""
    db_path = tmp_path / "conc_rep.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ing = _ingest("h1", "Report Date: 10/01/2026\nRDW-SD H 50.2 fl 39.0-46.0\n")
    r1 = repo.save_report(
        "u1",
        ing,
        parse_report(ing),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    ctx = build_report_analysis_context(repo, "u1", r1)
    fp = compute_report_context_fingerprint(ctx)

    note = ReportExplanationCreate(
        report_id=r1,
        user_id="u1",
        report_label="Lab Report 1",
        summary_text="Summary",
        source="INITIAL_GENERATION",
        retried=False,
        validation_status="VALID",
        warnings=[],
        findings=[],
        report_ids=[r1],
        context_fingerprint=fp,
        model_name="m",
    )
    barrier = threading.Barrier(2)
    ids: list[int] = []
    errors: list[Exception] = []

    def worker() -> None:
        try:
            local_repo = ReportRepository(db_path)
            barrier.wait(timeout=5.0)
            ids.append(local_repo.save_report_explanation("u1", note))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == []
    assert len(ids) == 2
    assert ids[0] == ids[1]
    assert len(repo.get_report_explanation_history("u1", r1)) == 1
    assert len(repo.get_report_explanations_for_user("u1")) == 1


def test_task_h_report_explanation_api_endpoints_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify POST/GET /api/v1/reports/{report_id}/explanations/* endpoints and ownership."""
    app = create_app(
        AppSettings(database_path=str(tmp_path / "api6jb.db"), environment="test")
    )
    app.dependency_overrides[get_ai_settings] = lambda: Settings(
        _env_file=None, groq_api_key="test-key-not-used"
    )
    client = TestClient(app, raise_server_exceptions=False)
    tok1 = client.post(
        "/api/v1/auth/register",
        json={"email": "h1@example.com", "password": "Password123!", "full_name": "H1"},
    ).json()["data"]["access_token"]
    tok2 = client.post(
        "/api/v1/auth/register",
        json={"email": "h2@example.com", "password": "Password123!", "full_name": "H2"},
    ).json()["data"]["access_token"]
    h1 = {"Authorization": f"Bearer {tok1}"}
    h2 = {"Authorization": f"Bearer {tok2}"}

    pdf = _build_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "RDW-SD H 50.2 fl 39.0-46.0",
        ]
    )
    r1 = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("r.pdf", pdf, "application/pdf")},
    ).json()["data"]["report"]["id"]

    # Unauthenticated -> 401.
    assert client.post(f"/api/v1/reports/{r1}/explanations/generate").status_code == 401

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_RDW_SD",
                    "narrative": "RDW-SD was 50.2 fL on 2026-01-10 (reference range 39.0 - 46.0 fL).",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)

    gen = client.post(f"/api/v1/reports/{r1}/explanations/generate", headers=h1)
    assert gen.status_code == 200
    exp_id = gen.json()["data"]["id"]

    hist = client.get(f"/api/v1/reports/{r1}/explanations", headers=h1)
    assert hist.status_code == 200
    assert len(hist.json()["data"]) == 1

    latest = client.get(f"/api/v1/reports/{r1}/explanations/latest", headers=h1)
    assert latest.status_code == 200
    assert latest.json()["data"]["id"] == exp_id

    by_id = client.get(f"/api/v1/reports/{r1}/explanations/{exp_id}", headers=h1)
    assert by_id.status_code == 200
    assert by_id.json()["data"]["id"] == exp_id

    # User 2 gets 404 on every Task H endpoint.
    assert (
        client.post(
            f"/api/v1/reports/{r1}/explanations/generate", headers=h2
        ).status_code
        == 404
    )
    assert (
        client.get(f"/api/v1/reports/{r1}/explanations", headers=h2).status_code == 404
    )
    assert (
        client.get(f"/api/v1/reports/{r1}/explanations/latest", headers=h2).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/reports/{r1}/explanations/{exp_id}", headers=h2
        ).status_code
        == 404
    )
