"""Day 4 hardening tests: dual-database user deletion, failure recovery, health, and config."""

import io
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.dependencies import get_ai_settings, get_chat_service
from app.main import create_app
from config.settings import Settings
from services.application.chat_service import LongitudinalChatService
from tests.test_day3c_chat_agent import _ScriptedFakeLlm


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _make_dual_user_chat_app(tmp_path: Path):
    db_path = tmp_path / "clinical.db"
    app = create_app(AppSettings(database_path=str(db_path), environment="test"))
    app.dependency_overrides[get_ai_settings] = lambda: Settings(
        _env_file=None, groq_api_key="test-key"
    )

    def _fake_agent_builder(*, tools: list[object]) -> LlmAgent:
        fake_llm: BaseLlm = _ScriptedFakeLlm(script_mode="greeting")
        return LlmAgent(
            name="test_agent",
            model=fake_llm,
            instruction="Test instruction",
            tools=tools,
        )

    def _override_chat_service() -> LongitudinalChatService:
        return LongitudinalChatService(
            repository=app.state.repository,
            session_service=app.state.chat_session_service,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            agent_builder=_fake_agent_builder,
        )

    app.dependency_overrides[get_chat_service] = _override_chat_service
    return app, db_path


def test_dual_database_user_data_deletion_and_two_user_isolation(tmp_path: Path) -> None:
    """DELETE /api/v1/user/data removes User A's clinical records and ADK sessions/events cleanly."""
    app, db_path = _make_dual_user_chat_app(tmp_path)
    chat_db_path = app.state.chat_session_db_path

    with TestClient(app, raise_server_exceptions=False) as client:
        reg_a = client.post(
            "/api/v1/auth/register",
            json={"email": "alice@example.com", "password": "Password123!", "full_name": "Alice"},
        )
        reg_b = client.post(
            "/api/v1/auth/register",
            json={"email": "bob@example.com", "password": "Password123!", "full_name": "Bob"},
        )
        user_a_id = reg_a.json()["data"]["user"]["id"]
        user_b_id = reg_b.json()["data"]["user"]["id"]
        h_a = {"Authorization": f"Bearer {reg_a.json()['data']['access_token']}"}
        h_b = {"Authorization": f"Bearer {reg_b.json()['data']['access_token']}"}

        # Upload clinical reports for both users.
        pdf_a = _build_digital_pdf(
            ["Lab One", "Report Date: 2026-02-01", "Hemoglobin 13.5 g/dL 13.0-17.0"]
        )
        pdf_b = _build_digital_pdf(
            ["Lab Two", "Report Date: 2026-02-02", "Hemoglobin 14.5 g/dL 13.0-17.0"]
        )
        assert (
            client.post(
                "/api/v1/reports/upload",
                headers=h_a,
                files={"file": ("a.pdf", pdf_a, "application/pdf")},
            ).status_code
            == 201
        )
        assert (
            client.post(
                "/api/v1/reports/upload",
                headers=h_b,
                files={"file": ("b.pdf", pdf_b, "application/pdf")},
            ).status_code
            == 201
        )

        # Create ADK chat sessions and persist events for both users.
        sa = client.post("/api/v1/chat/sessions", headers=h_a).json()["data"]["session_id"]
        sb = client.post("/api/v1/chat/sessions", headers=h_b).json()["data"]["session_id"]
        assert (
            client.post(
                f"/api/v1/chat/sessions/{sa}/messages",
                headers=h_a,
                json={"message": "Hello"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                f"/api/v1/chat/sessions/{sb}/messages",
                headers=h_b,
                json={"message": "Hello"},
            ).status_code
            == 200
        )

        # User A executes data reset.
        reset_resp = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h_a,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert reset_resp.status_code == 200
        assert reset_resp.json()["data"]["reset_completed"] is True

        # User A has zero clinical records and cannot retrieve old session IDs.
        assert client.get("/api/v1/reports", headers=h_a).json()["data"]["items"] == []
        assert client.get("/api/v1/chat/sessions", headers=h_a).json()["data"] == []
        assert client.get(f"/api/v1/chat/sessions/{sa}", headers=h_a).status_code == 404

        # User B's clinical records and chat sessions remain intact and accessible.
        assert len(client.get("/api/v1/reports", headers=h_b).json()["data"]["items"]) == 1
        b_sess = client.get(f"/api/v1/chat/sessions/{sb}", headers=h_b)
        assert b_sess.status_code == 200
        assert len(b_sess.json()["data"]["messages"]) >= 2

        # Direct SQLite check: User A has 0 sessions & 0 events; User B retains hers.
        with sqlite3.connect(chat_db_path) as chat_conn:
            a_sess_count = chat_conn.execute(
                "SELECT COUNT(*) FROM sessions WHERE user_id = ?;", (user_a_id,)
            ).fetchone()[0]
            a_evt_count = chat_conn.execute(
                "SELECT COUNT(*) FROM events WHERE user_id = ?;", (user_a_id,)
            ).fetchone()[0]
            b_evt_count = chat_conn.execute(
                "SELECT COUNT(*) FROM events WHERE user_id = ?;", (user_b_id,)
            ).fetchone()[0]
            assert a_sess_count == 0
            assert a_evt_count == 0
            assert b_evt_count >= 2

        with sqlite3.connect(db_path) as clin_conn:
            assert (
                clin_conn.execute(
                    "SELECT COUNT(*) FROM reports WHERE user_id = ?;", (user_a_id,)
                ).fetchone()[0]
                == 0
            )
            assert (
                clin_conn.execute(
                    "SELECT COUNT(*) FROM reports WHERE user_id = ?;", (user_b_id,)
                ).fetchone()[0]
                == 1
            )

        # Repeating deletion is safe and idempotent.
        repeat_resp = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h_a,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert repeat_resp.status_code == 200


def test_dual_database_reset_failure_preserves_safety_and_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chat deletion failure aborts before touching clinical DB; clinical failure allows safe retry."""
    app, _ = _make_dual_user_chat_app(tmp_path)

    with TestClient(app, raise_server_exceptions=False) as client:
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "retry@example.com", "password": "Password123!", "full_name": "Retry"},
        )
        headers = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}
        pdf = _build_digital_pdf(
            ["City Lab", "Report Date: 2026-03-01", "Hemoglobin 13.5 g/dL 13.0-17.0"]
        )
        client.post(
            "/api/v1/reports/upload",
            headers=headers,
            files={"file": ("r.pdf", pdf, "application/pdf")},
        )
        sess_id = client.post("/api/v1/chat/sessions", headers=headers).json()["data"][
            "session_id"
        ]

        # 1) Simulate chat deletion failure -> clinical data must remain intact.
        orig_delete_session = app.state.chat_session_service.delete_session

        async def _boom_delete(*_args, **_kwargs):
            raise RuntimeError("chat db locked")

        monkeypatch.setattr(app.state.chat_session_service, "delete_session", _boom_delete)
        fail_chat = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=headers,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert fail_chat.status_code == 503
        assert fail_chat.json()["success"] is False
        assert fail_chat.json()["error"]["code"] == "chat_deletion_failed"
        assert len(client.get("/api/v1/reports", headers=headers).json()["data"]["items"]) == 1
        assert client.get(f"/api/v1/chat/sessions/{sess_id}", headers=headers).status_code == 200

        # Restore chat deletion, simulate clinical deletion failure after chat deletion succeeds.
        monkeypatch.setattr(
            app.state.chat_session_service, "delete_session", orig_delete_session
        )
        orig_clin_delete = app.state.repository.delete_all_user_data

        def _boom_clin(*_args, **_kwargs):
            raise RuntimeError("clinical db failure")

        monkeypatch.setattr(app.state.repository, "delete_all_user_data", _boom_clin)
        fail_clin = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=headers,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert fail_clin.status_code == 503
        assert fail_clin.json()["success"] is False
        assert fail_clin.json()["error"]["code"] == "clinical_deletion_failed"
        # Chat sessions were deleted, clinical report still exists for retry.
        assert client.get("/api/v1/chat/sessions", headers=headers).json()["data"] == []
        assert len(client.get("/api/v1/reports", headers=headers).json()["data"]["items"]) == 1

        # 3) Restore clinical deletion and retry -> tolerates empty chat sessions and succeeds.
        monkeypatch.setattr(
            app.state.repository, "delete_all_user_data", orig_clin_delete
        )
        retry_ok = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=headers,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert retry_ok.status_code == 200
        assert retry_ok.json()["data"]["reset_completed"] is True
        assert client.get("/api/v1/reports", headers=headers).json()["data"]["items"] == []
