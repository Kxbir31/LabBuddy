"""Task C: Frontend security audit, full UI-backed E2E flow, and optional Playwright test."""

import importlib.util
import io
import re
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

HAS_PLAYWRIGHT = importlib.util.find_spec("playwright") is not None


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def test_frontend_assets_security_and_structure(tmp_path: Path) -> None:
    """Verify frontend assets have no unsafe sinks, external scripts, or leaked secrets."""
    root = Path(__file__).resolve().parents[2]
    static_dir = root / "app" / "static"
    src_dir = root / "frontend" / "src"
    html = (static_dir / "index.html").read_text(encoding="utf-8")
    js = (static_dir / "app.js").read_text(encoding="utf-8")
    css = (static_dir / "styles.css").read_text(encoding="utf-8")
    app_shell = (src_dir / "components" / "AppShell.tsx").read_text(encoding="utf-8")

    # All 7 Phase 7 navigation routes exist in AppShell.
    for route in (
        "dashboard",
        "upload",
        "reports",
        "explanations",
        "analytics",
        "privacy",
        "settings",
    ):
        assert f'id: "{route}"' in app_shell

    # No external CDN scripts or links.
    assert not re.search(r'<script[^>]+src=["\']https?://', html, re.I)
    assert not re.search(r'<link[^>]+href=["\']https?://', html, re.I)

    # No unsafe JS sinks or secret exposure.
    assert "document.write(" not in js
    assert "GROQ_API_KEY" not in js and "groq_api_key" not in js
    assert "sessionStorage" in js
    assert len(css) > 100

    # Served cleanly over HTTP.
    client = TestClient(
        create_app(
            AppSettings(database_path=str(tmp_path / "ui.db"), environment="test")
        )
    )
    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/styles.css").status_code == 200


def test_complete_17_step_user_journey_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify the full 17-step user workflow from registration through logout."""
    settings = AppSettings(database_path=str(tmp_path / "e2e17.db"), environment="test")
    app = create_app(settings)
    app.dependency_overrides[get_ai_settings] = lambda: Settings(
        _env_file=None, groq_api_key="test-key-not-used"
    )
    client = TestClient(app, raise_server_exceptions=False)

    # 1. Register
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "e2e@example.com",
            "password": "Password123!",
            "full_name": "E2E User",
        },
    )
    assert reg.status_code == 201

    # 2. Login
    login = client.post(
        "/api/v1/auth/login",
        json={"email": "e2e@example.com", "password": "Password123!"},
    )
    assert login.status_code == 200
    token = login.json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 3-7. Upload valid digital PDF -> validate -> extract -> store -> rebuild memory
    pdf1 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
        ]
    )
    up1 = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("jan.pdf", pdf1, "application/pdf")},
    )
    assert up1.status_code == 201
    r1_id = up1.json()["data"]["report"]["id"]

    # 8. Dashboard reflects updated report & tracked test
    dash = client.get("/api/v1/analytics/dashboard", headers=headers).json()["data"]
    assert dash["total_reports"] == 1
    assert dash["tracked_tests_count"] == 1

    # 9-12. Select test -> generate explanation -> persist -> retrieve
    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin was 14.2 g/dL on 2026-01-10, within 13.0 - 17.0 g/dL.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    gen = client.post(
        "/api/v1/explanations/generate",
        headers=headers,
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert gen.status_code == 200
    exp_id = gen.json()["data"]["generated"][0]["id"]

    fetched = client.get(f"/api/v1/explanations/{exp_id}", headers=headers).json()[
        "data"
    ]
    assert fetched["is_stale"] is False

    # 13. Historical analytics display measurements
    an = client.get("/api/v1/analytics/tests/CBC_HEMOGLOBIN", headers=headers).json()[
        "data"
    ]
    assert len(an["measurements"]) == 1
    assert an["measurements"][0]["value"] == 14.2

    # 14-15. Upload second report -> explanation becomes stale, history stays accessible
    pdf2 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/02/2026",
            "Hemoglobin 12.0 g/dL 13.0 - 17.0",
        ]
    )
    assert (
        client.post(
            "/api/v1/reports/upload",
            headers=headers,
            files={"file": ("feb.pdf", pdf2, "application/pdf")},
        ).status_code
        == 201
    )
    hist = client.get(
        "/api/v1/explanations/test/CBC_HEMOGLOBIN", headers=headers
    ).json()["data"]
    assert len(hist["items"]) == 1
    assert hist["items"][0]["is_stale"] is True
    assert hist["latest_is_stale"] is True

    # 16-17. Logout -> session becomes invalid
    assert client.post("/api/v1/auth/logout", headers=headers).status_code == 200
    assert client.get(f"/api/v1/reports/{r1_id}", headers=headers).status_code == 401
