"""Phase 6E & 6G tests: AI explanation generation, staleness, fallback, isolation, and history."""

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
    settings = AppSettings(database_path=str(tmp_path / "exp.db"), environment="test")
    app = create_app(settings)
    app.dependency_overrides[get_ai_settings] = lambda: Settings(
        _env_file=None,
        groq_api_key="test-key-not-used",
    )
    client = TestClient(app, raise_server_exceptions=False)
    r1 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "e1@example.com",
            "password": "Password123!",
            "full_name": "E One",
        },
    )
    r2 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "e2@example.com",
            "password": "Password123!",
            "full_name": "E Two",
        },
    )
    return client, r1.json()["data"]["access_token"], r2.json()["data"]["access_token"]


def test_generate_stale_regenerate_preserves_history_and_isolates_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Generation -> staleness on new report -> regeneration keeps full history and isolates users."""
    client, tok1, tok2 = _setup(tmp_path)
    pdf1 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
        ]
    )
    up1 = client.post(
        "/api/v1/reports/upload",
        headers={"Authorization": f"Bearer {tok1}"},
        files={"file": ("r1.pdf", pdf1, "application/pdf")},
    )
    assert up1.status_code == 201

    # Invalid test_id is rejected with 422.
    bad_gen = client.post(
        "/api/v1/explanations/generate",
        headers={"Authorization": f"Bearer {tok1}"},
        json={"test_ids": ["NON_EXISTENT_TEST"]},
    )
    assert bad_gen.status_code == 422

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin was 14.2 g/dL on 2026-01-10, within the reference range of 13.0 - 17.0 g/dL.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)

    gen1 = client.post(
        "/api/v1/explanations/generate",
        headers={"Authorization": f"Bearer {tok1}"},
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert gen1.status_code == 200
    notes1 = gen1.json()["data"]["generated"]
    assert len(notes1) == 1
    first_id = notes1[0]["id"]
    assert notes1[0]["source"] == "INITIAL_GENERATION"
    assert notes1[0]["is_stale"] is False
    assert "not a medical diagnosis" in notes1[0]["disclaimer"].lower()

    # User 2 cannot access User 1's explanation.
    assert (
        client.get(
            f"/api/v1/explanations/{first_id}",
            headers={"Authorization": f"Bearer {tok2}"},
        ).status_code
        == 404
    )
    u2_hist = client.get(
        "/api/v1/explanations/test/CBC_HEMOGLOBIN",
        headers={"Authorization": f"Bearer {tok2}"},
    )
    assert u2_hist.status_code == 200
    assert u2_hist.json()["data"]["items"] == []

    # Upload second report -> first explanation becomes stale.
    pdf2 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/02/2026",
            "Hemoglobin 12.1 g/dL 13.0 - 17.0",
        ]
    )
    up2 = client.post(
        "/api/v1/reports/upload",
        headers={"Authorization": f"Bearer {tok1}"},
        files={"file": ("r2.pdf", pdf2, "application/pdf")},
    )
    assert up2.status_code == 201

    stale_view = client.get(
        f"/api/v1/explanations/{first_id}",
        headers={"Authorization": f"Bearer {tok1}"},
    )
    assert stale_view.status_code == 200
    assert stale_view.json()["data"]["is_stale"] is True

    # Regenerate when LLM returns unsafe text -> deterministic fallback, history preserved.
    async def unsafe_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "You have anemia. Start taking iron supplements immediately.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", unsafe_runner)
    gen2 = client.post(
        "/api/v1/explanations/generate",
        headers={"Authorization": f"Bearer {tok1}"},
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert gen2.status_code == 200
    notes2 = gen2.json()["data"]["generated"]
    assert len(notes2) == 1
    assert notes2[0]["source"] == "DETERMINISTIC_FALLBACK"
    assert notes2[0]["is_stale"] is False

    # History contains BOTH old and new explanations (never overwritten).
    hist = client.get(
        "/api/v1/explanations/test/CBC_HEMOGLOBIN",
        headers={"Authorization": f"Bearer {tok1}"},
    )
    assert hist.status_code == 200
    items = hist.json()["data"]["items"]
    assert len(items) == 2
    assert items[0]["id"] == notes2[0]["id"]
    assert items[0]["is_stale"] is False
    assert items[1]["id"] == first_id
    assert items[1]["is_stale"] is True
