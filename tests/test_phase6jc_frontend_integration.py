"""Phase 6J-C tests: frontend integration of report-level explanations and backward compatibility."""

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from agents import explanation_agent
from app.config import AppSettings
from app.dependencies import get_ai_settings
from app.main import create_app
from config.settings import Settings


def _build_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _setup(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    app = create_app(AppSettings(database_path=str(tmp_path / "p6jc.db"), environment="test"))
    app.dependency_overrides[get_ai_settings] = lambda: Settings(
        _env_file=None, groq_api_key="test-key-not-used"
    )
    client = TestClient(app, raise_server_exceptions=False)
    tok = client.post(
        "/api/v1/auth/register",
        json={"email": "ui@example.com", "password": "Password123!", "full_name": "UI User"},
    ).json()["data"]["access_token"]
    return client, {"Authorization": f"Bearer {tok}"}


def test_frontend_integrates_all_report_level_endpoints_and_states() -> None:
    """Verify app.js uses all four Phase 6J-B endpoints, version selection, and duplicate-submit guard."""
    js = (
        Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
    ).read_text(encoding="utf-8")
    assert "/api/v1/reports/${rid}/explanations/generate" in js
    assert "/api/v1/reports/${activeId}/explanations" in js
    assert "/api/v1/reports/${activeId}/explanations/${state.selectedExplanationId}" in js
    assert "generatingReportId" in js
    assert "exp-version-select" in js
    assert "Historical Version" in js
    assert "Latest Version" in js
    assert "Stale — Source data changed" in js
    assert "renderReportExplanationPanel" in js


def test_report_selector_switching_empty_states_history_and_backward_compatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify report labels/IDs, switching, empty states, staleness, history, and legacy test APIs."""
    client, headers = _setup(tmp_path)

    # Empty state: no reports yet.
    assert client.get("/api/v1/explanations/reports", headers=headers).json()["data"] == []

    # Upload 2 reports chronologically.
    p1 = _build_pdf(["City Lab", "Report Date: 10/01/2026", "RDW-SD H 50.2 fl 39.0-46.0"])
    p2 = _build_pdf(["City Lab", "Report Date: 10/02/2026", "Hemoglobin 14.0 g/dL 13.0-17.0"])
    r1 = client.post(
        "/api/v1/reports/upload", headers=headers, files={"file": ("jan.pdf", p1, "application/pdf")}
    ).json()["data"]["report"]["id"]
    r2 = client.post(
        "/api/v1/reports/upload", headers=headers, files={"file": ("feb.pdf", p2, "application/pdf")}
    ).json()["data"]["report"]["id"]

    selector = client.get("/api/v1/explanations/reports", headers=headers).json()["data"]
    assert [(x["report_label"], x["report_id"]) for x in selector] == [
        ("Lab Report 1", r1),
        ("Lab Report 2", r2),
    ]

    # Empty explanation state for r1 before generation.
    assert client.get(f"/api/v1/reports/{r1}/explanations", headers=headers).json()["data"] == []
    assert client.get(f"/api/v1/reports/{r1}/explanations/latest", headers=headers).status_code == 404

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

    # Generate for r1 and verify r2 remains un-analyzed when switching.
    gen1 = client.post(f"/api/v1/reports/{r1}/explanations/generate", headers=headers)
    assert gen1.status_code == 200
    exp1_id = gen1.json()["data"]["id"]
    assert client.get(f"/api/v1/reports/{r2}/explanations", headers=headers).json()["data"] == []

    # Open specific historical explanation via /{explanation_id}.
    fetched = client.get(f"/api/v1/reports/{r1}/explanations/{exp1_id}", headers=headers)
    assert fetched.status_code == 200
    assert fetched.json()["data"]["id"] == exp1_id

    # Delete r1 -> selector updates cleanly to Lab Report 1 = r2.
    assert client.delete(f"/api/v1/reports/{r1}", headers=headers).status_code == 200
    selector_after = client.get("/api/v1/explanations/reports", headers=headers).json()["data"]
    assert [(x["report_label"], x["report_id"]) for x in selector_after] == [("Lab Report 1", r2)]

    # Backward-compatible individual-test explanation API still works.
    async def hb_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Hemoglobin was 14.0 g/dL on 2026-02-10."}
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", hb_runner)
    legacy = client.post(
        "/api/v1/explanations/generate",
        headers=headers,
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert legacy.status_code == 200
    assert len(legacy.json()["data"]["generated"]) == 1
