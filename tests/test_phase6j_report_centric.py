"""Phase 6J tests: report-centric AI explanations, abnormal-first dashboard, and user data reset."""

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


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _setup(tmp_path: Path) -> tuple[TestClient, str, str]:
    app = create_app(
        AppSettings(database_path=str(tmp_path / "p6j.db"), environment="test")
    )
    app.dependency_overrides[get_ai_settings] = lambda: Settings(
        _env_file=None, groq_api_key="test-key-not-used"
    )
    client = TestClient(app, raise_server_exceptions=False)
    r1 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "j1@example.com",
            "password": "Password123!",
            "full_name": "J One",
        },
    )
    r2 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "j2@example.com",
            "password": "Password123!",
            "full_name": "J Two",
        },
    )
    return client, r1.json()["data"]["access_token"], r2.json()["data"]["access_token"]


def test_report_centric_explanation_rdw_sd_h_retry_fallback_history_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One report produces one comprehensive explanation with RDW-SD H, validation, retry/fallback, and history."""
    client, tok1, tok2 = _setup(tmp_path)
    h1 = {"Authorization": f"Bearer {tok1}"}
    h2 = {"Authorization": f"Bearer {tok2}"}

    pdf1 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "RDW-SD H 50.2 fl 39.0-46.0",
            "Hemoglobin 11.5 g/dL 13.0-17.0",
            "WBC 6.8 10^3/uL 4.0-11.0",
        ]
    )
    up1 = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("report1.pdf", pdf1, "application/pdf")},
    )
    assert up1.status_code == 201
    r1_id = up1.json()["data"]["report"]["id"]

    # Report selector lists Lab Report 1 with RDW-SD H counted in abnormal findings.
    rep_list = client.get("/api/v1/explanations/reports", headers=h1).json()["data"]
    assert len(rep_list) == 1
    assert rep_list[0]["report_label"] == "Lab Report 1"
    assert rep_list[0]["verified_test_count"] == 3
    assert rep_list[0]["high_count"] == 1
    assert rep_list[0]["low_count"] == 1
    assert rep_list[0]["abnormal_count"] == 2
    assert rep_list[0]["has_explanation"] is False

    # Dashboard prioritizes HIGH (RDW-SD) -> LOW (Hemoglobin) -> NORMAL (WBC).
    dash = client.get("/api/v1/analytics/dashboard", headers=h1).json()["data"]
    assert [x["test_id"] for x in dash["high_results"]] == ["CBC_RDW_SD"]
    assert dash["high_results"][0]["value"] == 50.2
    assert [x["test_id"] for x in dash["low_results"]] == ["CBC_HEMOGLOBIN"]
    assert [x["test_id"] for x in dash["normal_results"]] == ["CBC_WBC"]
    assert [x["status"] for x in dash["latest_abnormal_results"]] == ["HIGH", "LOW"]

    # Corrective retry limited to 1 when initial fails per-test validation.
    calls = {"n": 0}

    async def retry_runner(workflow: object, prompt: str) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            return {
                "findings": [
                    {
                        "test_id": "CBC_RDW_SD",
                        "narrative": "You have anemia and value is 99.9.",
                    },
                    {
                        "test_id": "CBC_HEMOGLOBIN",
                        "narrative": "Hemoglobin was 11.5 g/dL.",
                    },
                    {"test_id": "CBC_WBC", "narrative": "WBC was 6.8 10^3/uL."},
                ]
            }
        return {
            "findings": [
                {
                    "test_id": "CBC_RDW_SD",
                    "narrative": "RDW-SD was 50.2 fL on 2026-01-10 (reference range 39.0 - 46.0 fL).",
                },
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin was 11.5 g/dL on 2026-01-10 (reference range 13.0 - 17.0 g/dL).",
                },
                {
                    "test_id": "CBC_WBC",
                    "narrative": "Total WBC Count was 6.8 on 2026-01-10 (reference range 4.0 - 11.0).",
                },
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", retry_runner)
    gen1 = client.post(f"/api/v1/explanations/reports/{r1_id}/generate", headers=h1)
    assert gen1.status_code == 200
    assert calls["n"] == 2
    exp1 = gen1.json()["data"]
    assert exp1["report_label"] == "Lab Report 1"
    assert exp1["source"] == "RETRY_GENERATION"
    assert "A. Overall Summary" in exp1["summary_text"]
    assert "B. Abnormal Findings" in exp1["summary_text"]
    assert "RDW-SD" in exp1["summary_text"]
    assert "50.2" in exp1["summary_text"]

    # User 2 cannot view or generate explanation for User 1's report.
    assert (
        client.get(f"/api/v1/explanations/reports/{r1_id}", headers=h2).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/explanations/reports/{r1_id}/generate", headers=h2
        ).status_code
        == 404
    )

    # Upload Lab Report 2 -> Lab Report 1 explanation becomes stale.
    pdf2 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/02/2026",
            "RDW-SD H 48.0 fl 39.0-46.0",
        ]
    )
    assert (
        client.post(
            "/api/v1/reports/upload",
            headers=h1,
            files={"file": ("report2.pdf", pdf2, "application/pdf")},
        ).status_code
        == 201
    )

    detail_stale = client.get(
        f"/api/v1/explanations/reports/{r1_id}", headers=h1
    ).json()["data"]
    assert detail_stale["latest_explanation"]["is_stale"] is True

    # Regenerate with unsafe LLM output -> DETERMINISTIC_FALLBACK, history preserves both versions.
    async def bad_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_RDW_SD", "narrative": "Take metformin immediately."}
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", bad_runner)
    gen2 = client.post(f"/api/v1/explanations/reports/{r1_id}/generate", headers=h1)
    assert gen2.status_code == 200
    assert gen2.json()["data"]["source"] == "DETERMINISTIC_FALLBACK"

    detail_after = client.get(
        f"/api/v1/explanations/reports/{r1_id}", headers=h1
    ).json()["data"]
    assert len(detail_after["explanation_history"]) == 2
    assert detail_after["explanation_history"][0]["source"] == "DETERMINISTIC_FALLBACK"
    assert detail_after["explanation_history"][1]["source"] == "RETRY_GENERATION"


def test_user_data_reset_is_atomic_isolated_and_allows_fresh_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DELETE /api/v1/user/data resets User 1 cleanly without touching User 2 or deleting User 1's account."""
    client, tok1, tok2 = _setup(tmp_path)
    h1 = {"Authorization": f"Bearer {tok1}"}
    h2 = {"Authorization": f"Bearer {tok2}"}

    # Second login session for User 1 (should be revoked after reset).
    tok1_other = client.post(
        "/api/v1/auth/login",
        json={"email": "j1@example.com", "password": "Password123!"},
    ).json()["data"]["access_token"]

    pdf1 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0-17.0",
        ]
    )
    pdf2 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 11/01/2026",
            "Hemoglobin 13.9 g/dL 13.0-17.0",
        ]
    )
    r1_id = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("u1.pdf", pdf1, "application/pdf")},
    ).json()["data"]["report"]["id"]
    r2_id = client.post(
        "/api/v1/reports/upload",
        headers=h2,
        files={"file": ("u2.pdf", pdf2, "application/pdf")},
    ).json()["data"]["report"]["id"]

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Hemoglobin was 14.2 g/dL."}
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    assert (
        client.post(
            f"/api/v1/explanations/reports/{r1_id}/generate", headers=h1
        ).status_code
        == 200
    )

    # Wrong confirmation phrase or unconfirmed request is rejected.
    assert (
        client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h1,
            json={"confirm": True, "confirmation_phrase": "WRONG"},
        ).status_code
        == 422
    )
    assert (
        client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h1,
            json={"confirm": False, "confirmation_phrase": "DELETE MY DATA"},
        ).status_code
        == 422
    )
    assert client.get("/api/v1/reports", headers=h1).json()["data"]["items"] != []

    # Confirmed reset deletes all User 1 data, retains User 1 account + current session, revokes other session.
    reset_resp = client.request(
        "DELETE",
        "/api/v1/user/data",
        headers=h1,
        json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
    )
    assert reset_resp.status_code == 200
    assert reset_resp.json()["data"]["reset_completed"] is True
    assert reset_resp.json()["data"]["account_retained"] is True

    # Current session still valid; other session revoked.
    assert client.get("/api/v1/auth/me", headers=h1).status_code == 200
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {tok1_other}"}
        ).status_code
        == 401
    )

    # All User 1 data is gone.
    dash1 = client.get("/api/v1/analytics/dashboard", headers=h1).json()["data"]
    assert dash1["total_reports"] == 0
    assert dash1["tracked_tests_count"] == 0
    assert dash1["explanations_total"] == 0
    assert client.get("/api/v1/reports", headers=h1).json()["data"]["items"] == []
    assert (
        client.get(f"/api/v1/explanations/reports/{r1_id}", headers=h1).status_code
        == 404
    )

    # User 2's data is untouched.
    assert len(client.get("/api/v1/reports", headers=h2).json()["data"]["items"]) == 1
    assert client.get(f"/api/v1/reports/{r2_id}", headers=h2).status_code == 200

    # Repeated reset is safe; User 1 can upload fresh report after reset.
    assert (
        client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h1,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/api/v1/reports/upload",
            headers=h1,
            files={"file": ("fresh.pdf", pdf1, "application/pdf")},
        ).status_code
        == 201
    )


def test_frontend_removed_individual_test_selector_and_has_reset_controls() -> None:
    """Verify React frontend uses report-centric explanations, abnormal-first dashboard, and reset UI."""
    src_dir = Path(__file__).resolve().parents[1] / "frontend" / "src"
    dash = (src_dir / "pages" / "DashboardPage.tsx").read_text(encoding="utf-8")
    exp = (src_dir / "pages" / "ExplanationsPage.tsx").read_text(encoding="utf-8")
    settings = (src_dir / "pages" / "SettingsPage.tsx").read_text(encoding="utf-8")
    assert "exp-test-select" not in exp
    assert "/api/v1/explanations/reports" in exp
    assert "high_results" in dash
    assert "low_results" in dash
    assert "Current Out-of-Range Findings" in dash
    assert "Reset All My Data" in settings
    assert "DELETE MY DATA" in settings
    assert "/api/v1/user/data" in settings
