"""Day 4 hardening tests: dual-database user deletion, failure recovery, health, and config."""

import io
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, letter
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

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


def test_health_readiness_for_dual_databases_and_recovery(tmp_path: Path) -> None:
    """Health checks cover uninitialized chat DB, initialized both DBs, failures, and recovery."""
    db_path = tmp_path / "lab.db"
    app = create_app(AppSettings(database_path=str(db_path), environment="test"))
    chat_db_path = app.state.chat_session_db_path

    with TestClient(app, raise_server_exceptions=False) as client:
        # 1) Chat database not yet initialized -> healthy & uninitialized without creating file.
        h1 = client.get("/api/v1/health")
        assert h1.status_code == 200
        assert h1.json()["data"]["status"] == "healthy"
        assert h1.json()["data"]["database"] == "ok"
        assert h1.json()["data"]["chat_database"] == "uninitialized"
        assert not chat_db_path.exists()

        # 2) Initialize chat DB by registering & creating a chat session -> both DBs ok.
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "h@example.com", "password": "Password123!", "full_name": "Health"},
        )
        headers = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}
        assert client.post("/api/v1/chat/sessions", headers=headers).status_code == 201
        assert chat_db_path.is_file()

        h2 = client.get("/api/v1/health")
        assert h2.status_code == 200
        assert h2.json()["data"]["database"] == "ok"
        assert h2.json()["data"]["chat_database"] == "ok"

        # 3) Chat database unavailable (corrupt file) -> 503 degraded; restore -> 200.
        valid_chat_bytes = chat_db_path.read_bytes()
        chat_db_path.write_bytes(b"not a valid sqlite file")
        h3 = client.get("/api/v1/health")
        assert h3.status_code == 503
        assert h3.json()["success"] is False
        assert h3.json()["data"]["status"] == "degraded"
        assert h3.json()["data"]["chat_database"] == "unavailable"
        assert h3.json()["data"]["database"] == "ok"

        chat_db_path.write_bytes(valid_chat_bytes)
        h4 = client.get("/api/v1/health")
        assert h4.status_code == 200
        assert h4.json()["data"]["chat_database"] == "ok"

        # 4) Clinical database unavailable (removed) -> 503 without creating empty 0-byte file; restore -> 200.
        valid_clin_bytes = db_path.read_bytes()
        db_path.unlink()
        h5 = client.get("/api/v1/health")
        assert h5.status_code == 503
        assert h5.json()["data"]["status"] == "degraded"
        assert h5.json()["data"]["database"] == "unavailable"
        assert not db_path.exists()

        db_path.write_bytes(valid_clin_bytes)
        h6 = client.get("/api/v1/health")
        assert h6.status_code == 200
        assert h6.json()["data"]["status"] == "healthy"
        assert h6.json()["data"]["database"] == "ok"


def test_production_secret_key_validation_and_dev_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Production rejects missing/default/short SECRET_KEY without leaking; dev generates ephemeral."""
    monkeypatch.delenv("SECRET_KEY", raising=False)
    for bad_secret in (
        "",
        "replace_with_a_long_random_secret_in_production",
        "changeme",
        "too-short-secret-value",
    ):
        with pytest.raises(ValueError) as exc_info:
            AppSettings(
                _env_file=None,
                environment="production",
                database_path=str(tmp_path / "p.db"),
                secret_key=bad_secret,
            )
        if bad_secret:
            assert bad_secret not in str(exc_info.value)

    dev_settings = AppSettings(
        _env_file=None,
        environment="development",
        database_path=str(tmp_path / "dev.db"),
    )
    assert len(dev_settings.secret_key) >= 32

    valid_prod = AppSettings(
        _env_file=None,
        environment="production",
        database_path=str(tmp_path / "ok.db"),
        secret_key="x" * 40,
    )
    assert len(valid_prod.secret_key) == 40


def _make_table_pdf(
    table_rows: list[list[str]],
    *,
    extra_lines: list[str] | None = None,
    date_line: str = "Report Date: 10/01/2026",
) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont("Helvetica", 11)
    c.drawString(50, 780, "City Diagnostics Lab")
    c.drawString(50, 760, date_line)
    y = 735
    for line in extra_lines or []:
        c.drawString(50, y, line)
        y -= 16
    if table_rows:
        t = Table(table_rows, colWidths=[140, 80, 80, 140])
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.black)]))
        t.wrapOn(c, 440, 400)
        t.drawOn(c, 50, 560)
    c.save()
    return buf.getvalue()


def test_report_summary_exposes_verified_needs_review_and_unparsed_counts(
    tmp_path: Path,
) -> None:
    """Report list, upload, and detail expose explicit status counts and tolerate malformed metadata."""
    db_path = tmp_path / "reports_status.db"
    app = create_app(AppSettings(database_path=str(db_path), environment="test"))

    with TestClient(app, raise_server_exceptions=False) as client:
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "rep@example.com", "password": "Password123!", "full_name": "Rep"},
        )
        headers = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}

        # Report 1: clean processed report (only Hemoglobin -> VERIFIED, 0 unparsed rows).
        pdf_clean = _make_table_pdf(
            [
                ["Test", "Result", "Unit", "Reference Range"],
                ["Hemoglobin", "14.0", "g/dL", "13.0 - 17.0"],
            ],
            date_line="Report Date: 10/01/2026",
        )
        up_clean = client.post(
            "/api/v1/reports/upload",
            headers=headers,
            files={"file": ("clean.pdf", pdf_clean, "application/pdf")},
        )
        assert up_clean.status_code == 201
        clean_rep = up_clean.json()["data"]["report"]
        assert clean_rep["processing_status"] == "processed"
        assert clean_rep["result_count"] == 1
        assert clean_rep["verified_count"] == 1
        assert clean_rep["needs_review_count"] == 0
        assert clean_rep["unparsed_row_count"] == 0

        # Report 2: mixed report (1 verified + 1 unmapped NEEDS_REVIEW + 1 unparsed row).
        pdf_mixed = _make_table_pdf(
            [
                ["Test", "Result", "Unit", "Reference Range"],
                ["Hemoglobin", "13.2", "g/dL", "13.0 - 17.0"],
                ["Unknown Marker Alpha", "55.0", "mg/dL", "10 - 40"],
                ["Unparsed Garbled Row", "###", "??", "---"],
            ],
            date_line="Report Date: 15/02/2026",
        )
        up_mixed = client.post(
            "/api/v1/reports/upload",
            headers=headers,
            files={"file": ("mixed.pdf", pdf_mixed, "application/pdf")},
        )
        assert up_mixed.status_code == 201
        mixed_payload = up_mixed.json()["data"]
        mixed_rep = mixed_payload["report"]
        assert mixed_rep["processing_status"] == "needs_review"
        assert mixed_rep["verified_count"] == 1
        assert mixed_rep["needs_review_count"] >= 1
        assert (
            mixed_rep["verified_count"] + mixed_rep["needs_review_count"]
            == mixed_rep["result_count"]
        )
        assert mixed_rep["unparsed_row_count"] == mixed_payload["unparsed_row_count"]

        # Verify list endpoint returns newest first with matching counts.
        list_resp = client.get("/api/v1/reports?page=1&page_size=10", headers=headers)
        assert list_resp.status_code == 200
        items = list_resp.json()["data"]["items"]
        assert len(items) == 2
        assert items[0]["id"] == mixed_rep["id"]
        assert items[0]["processing_status"] == "needs_review"
        assert items[0]["verified_count"] == 1
        assert items[0]["needs_review_count"] == mixed_rep["needs_review_count"]
        assert items[1]["id"] == clean_rep["id"]
        assert items[1]["processing_status"] == "processed"
        assert items[1]["verified_count"] == 1
        assert items[1]["needs_review_count"] == 0

        # Verify detail endpoint matches counts cleanly.
        det_resp = client.get(f"/api/v1/reports/{mixed_rep['id']}", headers=headers)
        assert det_resp.status_code == 200
        det_summary = det_resp.json()["data"]["report"]
        assert det_summary["processing_status"] == "needs_review"
        assert det_summary["verified_count"] == 1
        assert det_summary["needs_review_count"] == mixed_rep["needs_review_count"]

        # Simulate malformed metadata payload shape -> must degrade safely to unparsed_row_count=0.
        with sqlite3.connect(db_path) as conn:
            conn.execute(
                "UPDATE reports SET extraction_metadata_json = ? WHERE id = ?;",
                ('{"unparsed_rows": "corrupt", "unparsed_row_count": true}', mixed_rep["id"]),
            )
            conn.commit()
        safe_list = client.get("/api/v1/reports", headers=headers)
        assert safe_list.status_code == 200
        assert safe_list.json()["data"]["items"][0]["unparsed_row_count"] == 0

        from services.application.report_service import ReportAppService

        assert ReportAppService._extract_unparsed_row_count(None) == 0
        assert ReportAppService._extract_unparsed_row_count(["unexpected"]) == 0
        assert ReportAppService._extract_unparsed_row_count({"unparsed_row_count": -5}) == 0

        # Verify repository batch helper handles empty parameter list and returns counts matching history.
        repo = app.state.repository
        user_id = reg.json()["data"]["user"]["id"]
        assert repo.get_user_verified_history_counts(user_id, []) == {}
        assert repo.get_user_test_profiles_by_ids(user_id, []) == {}
        counts_map = repo.get_user_verified_history_counts(user_id, ["CBC_HEMOGLOBIN"])
        assert counts_map["CBC_HEMOGLOBIN"] == 2
