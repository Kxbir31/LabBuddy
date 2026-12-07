"""Task E: Explanation pipeline integration, failure modes, retry cap, and fallback."""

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


def _setup_with_report(tmp_path: Path) -> tuple[TestClient, dict[str, str]]:
    settings = AppSettings(
        database_path=str(tmp_path / "exp_e2e.db"), environment="test"
    )
    app = create_app(settings)
    app.dependency_overrides[get_ai_settings] = lambda: Settings(
        _env_file=None, groq_api_key="gsk_secret_should_never_leak"
    )
    client = TestClient(app, raise_server_exceptions=False)
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "pe@example.com",
            "password": "Password123!",
            "full_name": "PE User",
        },
    )
    headers = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}
    pdf = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
        ]
    )
    assert (
        client.post(
            "/api/v1/reports/upload",
            headers=headers,
            files={"file": ("hb.pdf", pdf, "application/pdf")},
        ).status_code
        == 201
    )
    return client, headers


@pytest.mark.parametrize(
    "exc_to_raise",
    [
        TimeoutError("Groq request timed out"),
        ConnectionResetError("Connection reset by peer"),
    ],
)
def test_groq_network_failures_fall_back_safely_without_key_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, exc_to_raise: Exception
) -> None:
    """Timeouts and connection resets fall back to DETERMINISTIC_FALLBACK without leaking keys."""
    client, headers = _setup_with_report(tmp_path)

    async def failing_runner(workflow: object, prompt: str) -> object:
        raise exc_to_raise

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", failing_runner)
    resp = client.post(
        "/api/v1/explanations/generate",
        headers=headers,
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert "gsk_secret_should_never_leak" not in str(body)
    note = body["data"]["generated"][0]
    assert note["source"] == "DETERMINISTIC_FALLBACK"
    assert "14.2" in note["narrative"]


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not valid json",
        {"findings": []},
        {"wrong_key": 123},
    ],
)
def test_malformed_or_empty_llm_output_triggers_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_payload: object
) -> None:
    """Malformed or empty LLM outputs never reach the user; fallback is persisted instead."""
    client, headers = _setup_with_report(tmp_path)

    async def bad_runner(workflow: object, prompt: str) -> object:
        return bad_payload

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", bad_runner)
    resp = client.post(
        "/api/v1/explanations/generate",
        headers=headers,
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["generated"][0]["source"] == "DETERMINISTIC_FALLBACK"


def test_corrective_retry_succeeds_once_and_does_not_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Initial claim validation failure triggers at most one retry; valid retry yields RETRY_GENERATION."""
    client, headers = _setup_with_report(tmp_path)
    calls = {"count": 0}

    async def retry_runner(workflow: object, prompt: str) -> object:
        calls["count"] += 1
        if calls["count"] == 1:
            return {
                "findings": [
                    {
                        "test_id": "CBC_HEMOGLOBIN",
                        "narrative": "You have anemia and hemoglobin was 99.9 g/dL.",
                    }
                ]
            }
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin was 14.2 g/dL on 2026-01-10, within 13.0 - 17.0 g/dL.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", retry_runner)
    resp = client.post(
        "/api/v1/explanations/generate",
        headers=headers,
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert resp.status_code == 200
    assert calls["count"] == 2
    note = resp.json()["data"]["generated"][0]
    assert note["source"] == "RETRY_GENERATION"
    assert note["retried"] is True


def test_db_persistence_failure_and_empty_context_return_422_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """DB persistence failure and missing test context return safe 422 errors."""
    # Missing test context (no reports uploaded)
    settings = AppSettings(
        database_path=str(tmp_path / "empty_ctx.db"), environment="test"
    )
    app = create_app(settings)
    client = TestClient(app, raise_server_exceptions=False)
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "noc@example.com",
            "password": "Password123!",
            "full_name": "NoCtx",
        },
    )
    h_empty = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}
    r_empty = client.post("/api/v1/explanations/generate", headers=h_empty, json={})
    assert r_empty.status_code == 422

    # DB persistence failure
    client2, h2 = _setup_with_report(tmp_path / "sub")
    repo = client2.app.state.repository
    monkeypatch.setattr(
        repo,
        "save_explanation_notes",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("disk full")),
    )

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin was 14.2 g/dL on 2026-01-10.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    r_fail = client2.post(
        "/api/v1/explanations/generate",
        headers=h2,
        json={"test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert r_fail.status_code == 422
    assert "disk full" not in str(r_fail.json())
    assert "gsk_secret_should_never_leak" not in str(r_fail.json())
