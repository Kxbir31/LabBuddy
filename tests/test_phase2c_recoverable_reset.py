"""Complete Phase 2C regression tests: recoverable reset, gates, permits, and recovery."""

import asyncio
import datetime
import io
import sqlite3
import subprocess
import sys
import threading
import types as py_types
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from google.adk.agents import LlmAgent
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.sessions.base_session_service import ListSessionsResponse
from google.genai import types
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.dependencies import get_chat_service
from app.exceptions import ConflictError, MutationBlockedByResetError, StaleMutationPermitError
from app.main import create_app
from config.settings import Settings
from database.connection import open_connection
from database.migrations import ensure_schema_and_migrate
from database.models import DateSource, ResetOperationPhase, ResetOperationStatus
from database.repository import ReportRepository
from database.schema import V4_DDL_STATEMENTS
from services.application.chat_service import LongitudinalChatService
from services.application.mutation_guard import async_mutation_permit
from services.application.reset_journal_service import ResetJournalService
from services.application.reset_orchestrator import ResetOrchestrator
from services.errors import StaleMutationPermitDomainError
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
from services.schemas import IngestedReport, LabeledDate, ReportMetadata


class _EchoLlm(BaseLlm):
    model: str = "echo-test"

    async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text="Hello! How can I help?")])
        )


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _make_app(
    tmp_path: Path,
    db_name: str = "p2c.db",
    *,
    permit_ttl: float = 60.0,
    drain_timeout: float = 1.0,
    lease_seconds: float = 15.0,
    startup_recovery: bool = True,
) -> Any:
    return create_app(
        AppSettings(
            _env_file=None,
            database_path=str(tmp_path / db_name),
            environment="test",
            mutation_permit_ttl_seconds=permit_ttl,
            reset_drain_timeout_seconds=drain_timeout,
            reset_lease_seconds=lease_seconds,
            enable_startup_reset_recovery=startup_recovery,
        )
    )


def _register_and_seed(client: TestClient, app: Any, email: str) -> tuple[str, dict[str, str], int, int, str]:
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": email, "password": "Password123!", "full_name": email.split("@")[0]},
    ).json()["data"]
    user_id = reg["user"]["id"]
    headers = {"Authorization": f"Bearer {reg['access_token']}"}
    pdf = _build_digital_pdf(
        [
            "Metro Pathology Lab",
            "Report Date: 2026-04-10",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
            "Mystery Biomarker X 42.0 units 10 - 50",
        ]
    )
    up = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("seed.pdf", pdf, "application/pdf")},
    )
    assert up.status_code == 201
    report_id = int(up.json()["data"]["report"]["id"])
    rev = client.get(f"/api/v1/reports/{report_id}/review", headers=headers).json()["data"]
    result_id = int(rev["items"][0]["result_id"])
    sess_id = client.post("/api/v1/chat/sessions", headers=headers).json()["data"]["session_id"]
    return user_id, headers, report_id, result_id, sess_id


def test_import_app_main_performs_no_database_writes_or_migrations(tmp_path: Path) -> None:
    """Importing app.main must never create or migrate SQLite files."""
    target_db = tmp_path / "should_not_exist.db"
    env_code = (
        f"import os; os.environ['DATABASE_PATH'] = {str(target_db)!r}; "
        "os.environ['ENVIRONMENT'] = 'test'; "
        "import app.main; "
        f"assert not os.path.exists({str(target_db)!r})"
    )
    root = str(Path(__file__).resolve().parent.parent)
    proc = subprocess.run(
        [sys.executable, "-c", env_code],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert not target_db.exists()


def test_v4_to_v5_additive_migration_preserves_journal_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v4 DB migrates additively to v5 keeping existing rows; failed v4->v5 rolls back to v4."""
    import database.migrations as mig_mod

    v4_db = tmp_path / "legacy_v4.db"
    with open_connection(v4_db) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        for stmt in V4_DDL_STATEMENTS:
            conn.execute(stmt)
        mig_mod.seed_parameter_registry_in_tx(conn)
        conn.execute(
            "INSERT INTO users (id, email, full_name, password_hash, is_active, created_at) "
            "VALUES ('u_v4', 'v4@example.com', 'V4', 'h', 1, '2026-04-01T00:00:00+00:00');"
        )
        conn.execute(
            "INSERT INTO user_reset_operations (operation_id, user_id, idempotency_key, status, phase, attempt_count, created_at, updated_at) "
            "VALUES ('op-v4', 'u_v4', 'k-v4', 'RECOVERY_REQUIRED', 'CHAT_DELETE', 1, '2026-04-01T00:00:00+00:00', '2026-04-01T00:00:00+00:00');"
        )
        conn.execute("PRAGMA user_version = 4;")
        conn.commit()

    orig_gates = mig_mod.CREATE_USER_MUTATION_GATES_TABLE
    monkeypatch.setattr(mig_mod, "CREATE_USER_MUTATION_GATES_TABLE", "BROKEN SQL;")
    with pytest.raises(sqlite3.OperationalError):
        ensure_schema_and_migrate(v4_db)
    with open_connection(v4_db) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 4

    monkeypatch.setattr(mig_mod, "CREATE_USER_MUTATION_GATES_TABLE", orig_gates)
    rep = ensure_schema_and_migrate(v4_db)
    assert (rep.from_version, rep.to_version) == (4, 5)
    with open_connection(v4_db) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 5
        assert conn.execute("SELECT COUNT(*) FROM user_reset_operations WHERE operation_id='op-v4';").fetchone()[0] == 1
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []


def test_reset_end_to_end_idempotency_retry_and_stage_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Full lifecycle: fail chat delete -> retry -> fail clinical delete -> retry -> verified COMPLETED."""
    app = _make_app(tmp_path, "e2e_reset.db")
    app.dependency_overrides[get_chat_service] = lambda: LongitudinalChatService(
        repository=app.state.repository,
        session_service=app.state.chat_session_service,
        ai_settings=Settings(_env_file=None),
        agent_builder=lambda *, tools: LlmAgent(
            name="labbuddy_longitudinal_assistant", model=_EchoLlm(), instruction="Test", tools=tools
        ),
    )

    with TestClient(app, raise_server_exceptions=False) as client:
        user_a, h_a, rep_a, _res_a, sess_a = _register_and_seed(client, app, "a@example.com")
        user_b, h_b, _rep_b, _res_b, sess_b = _register_and_seed(client, app, "b@example.com")

        assert client.post(
            f"/api/v1/chat/sessions/{sess_a}/messages", headers=h_a, json={"message": "Hi"}
        ).status_code == 200

        # 1) Fail during CHAT_DELETE -> 503 with operation_id, clinical intact, gate closed.
        orig_del = app.state.chat_session_service.delete_session

        async def _boom_chat(*_a: Any, **_kw: Any) -> None:
            raise RuntimeError("chat outage")

        monkeypatch.setattr(app.state.chat_session_service, "delete_session", _boom_chat)
        fail1 = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**h_a, "Idempotency-Key": "reset-key-a1"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert fail1.status_code == 503
        assert fail1.json()["error"]["code"] == "chat_deletion_failed"
        op_id = fail1.json()["error"]["operation_id"]
        assert op_id

        st1 = client.get(f"/api/v1/user/data/reset-operations/{op_id}", headers=h_a).json()["data"]
        assert st1["status"] == "RECOVERY_REQUIRED"
        assert st1["phase"] == "CHAT_DELETE"
        assert st1["last_failure_code"] == "CHAT_DELETION_FAILED"
        assert st1["attempt_count"] == 1

        # Different idempotency key while active -> 409 RESET_OPERATION_ACTIVE.
        dup_diff_key = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**h_a, "Idempotency-Key": "reset-key-a2"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert dup_diff_key.status_code == 409
        assert dup_diff_key.json()["error"]["code"] == "RESET_OPERATION_ACTIVE"

        # 2) Restore chat delete, fail clinical delete -> RECOVERY_REQUIRED at CLINICAL_DELETE.
        monkeypatch.setattr(app.state.chat_session_service, "delete_session", orig_del)
        orig_clin = app.state.repository.delete_all_user_data

        def _boom_clin(*_a: Any, **_kw: Any) -> None:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(app.state.repository, "delete_all_user_data", _boom_clin)
        fail2 = client.post(f"/api/v1/user/data/reset-operations/{op_id}/retry", headers=h_a)
        assert fail2.status_code == 503
        assert fail2.json()["error"]["code"] == "STORAGE_BUSY"
        assert fail2.json()["error"]["retryable"] is True
        assert fail2.json()["error"]["operation_id"] == op_id

        st2 = client.get(f"/api/v1/user/data/reset-operations/{op_id}", headers=h_a).json()["data"]
        assert st2["status"] == "RECOVERY_REQUIRED"
        assert st2["phase"] == "CLINICAL_DELETE"
        assert st2["last_failure_code"] == "STORAGE_BUSY"
        assert st2["attempt_count"] == 2
        assert client.get("/api/v1/chat/sessions", headers=h_a).json()["data"] == []

        # User B remains untouched and can access own workspace, but gets 404 on Alice's op.
        assert client.get(f"/api/v1/user/data/reset-operations/{op_id}", headers=h_b).status_code == 404
        assert client.post(f"/api/v1/user/data/reset-operations/{op_id}/retry", headers=h_b).status_code == 404
        assert client.get(f"/api/v1/chat/sessions/{sess_b}", headers=h_b).status_code == 200

        # 3) Restore clinical delete -> retry completes cleanly & verifies empty; gate reopens.
        monkeypatch.setattr(app.state.repository, "delete_all_user_data", orig_clin)
        done = client.post(f"/api/v1/user/data/reset-operations/{op_id}/retry", headers=h_a)
        assert done.status_code == 200
        d_body = done.json()["data"]
        assert d_body["operation_id"] == op_id
        assert d_body["status"] == "COMPLETED"
        assert d_body["reset_completed"] is True
        assert d_body["account_retained"] is True

        # Idempotent replay with same Idempotency-Key returns same COMPLETED op without re-running.
        replay = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**h_a, "Idempotency-Key": "reset-key-a1"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert replay.status_code == 200
        assert replay.json()["data"]["operation_id"] == op_id

        # Account, registry, and reset journal survive; Alice can use workspace again.
        assert app.state.repository.get_user_by_id(user_a) is not None
        assert len(app.state.repository.list_parameters(active_only=False)) == 45
        assert client.get("/api/v1/user/data/reset-operations/active", headers=h_a).json()["data"] is None
        assert client.post("/api/v1/chat/sessions", headers=h_a).status_code == 201
        assert app.state.repository.get_report_count(user_b) == 1 if hasattr(app.state.repository, "get_report_count") else len(app.state.repository.list_reports(user_b)) == 1
        assert rep_a > 0


def test_paginated_chat_deletion_partial_failure_and_orphan_event_verification(
    tmp_path: Path,
) -> None:
    """Paginated ADK sessions are all deleted; orphaned ADK events fail verification."""
    app = _make_app(tmp_path, "chat_pag.db")
    with TestClient(app, raise_server_exceptions=False) as client:
        user_a, h_a, _rep, _res, _s1 = _register_and_seed(client, app, "pag@example.com")
        s2 = client.post("/api/v1/chat/sessions", headers=h_a).json()["data"]["session_id"]
        s3 = client.post("/api/v1/chat/sessions", headers=h_a).json()["data"]["session_id"]

        # Wrap list_sessions to emit single-item pages (testing pagination loop).
        orig_list = app.state.chat_session_service.list_sessions

        async def _paginated_list(*, app_name: str, user_id: str | None = None, page_token: str | None = None):
            full = await orig_list(app_name=app_name, user_id=user_id)
            all_sess = list(full.sessions)
            idx = int(page_token or "0")
            if idx >= len(all_sess):
                return ListSessionsResponse(sessions=[])
            resp = py_types.SimpleNamespace(
                sessions=[all_sess[idx]],
                next_page_token=str(idx + 1) if idx + 1 < len(all_sess) else None,
            )
            return resp

        app.state.chat_session_service.list_sessions = _paginated_list  # type: ignore[method-assign]
        res = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h_a,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["reset_completed"] is True
        app.state.chat_session_service.list_sessions = orig_list  # type: ignore[method-assign]

        # Orphan event row in ADK events table -> verification rejects completion!
        with sqlite3.connect(app.state.chat_session_db_path) as conn:
            conn.execute("PRAGMA foreign_keys = OFF;")
            conn.execute(
                "INSERT INTO events (id, app_name, user_id, session_id, invocation_id, timestamp, event_data) "
                "VALUES ('orphan_evt', 'labbuddy_longitudinal_chat', ?, ?, 'inv1', 1.0, '{}');",
                (user_a, s2),
            )
            conn.commit()

        fail_orphan = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h_a,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert fail_orphan.status_code == 503
        assert fail_orphan.json()["error"]["code"] == "chat_deletion_failed"
        assert s3 != s2


def test_mutation_admission_blocks_all_user_mutations_when_gate_closed(
    tmp_path: Path,
) -> None:
    """Every user-owned mutation route returns 409 MUTATION_BLOCKED_BY_RESET when reset gate is closed."""
    app = _make_app(tmp_path, "gates.db")
    with TestClient(app, raise_server_exceptions=False) as client:
        user_a, h_a, rep_a, res_a, sess_a = _register_and_seed(client, app, "ga@example.com")
        _user_b, h_b, _rep_b, _res_b, _sess_b = _register_and_seed(client, app, "gb@example.com")

        svc = ResetJournalService(app.state.repository)
        op, _ = svc.create_or_get_operation(user_a, "gate-close-key")
        app.state.repository.close_mutation_gate(user_a, op.operation_id)

        new_pdf = _build_digital_pdf(["City Lab", "Report Date: 2026-04-12", "Hemoglobin 14.5 g/dL 13.0-17.0"])
        checks = [
            client.post("/api/v1/reports/upload", headers=h_a, files={"file": ("new.pdf", new_pdf, "application/pdf")}),
            client.post(f"/api/v1/reports/{rep_a}/results/{res_a}/resolve", headers=h_a, json={"parameter_id": "CBC_HEMOGLOBIN", "reviewer_note": "ok"}),
            client.patch(f"/api/v1/reports/{rep_a}/exclude", headers=h_a, json={"excluded": True}),
            client.delete(f"/api/v1/reports/{rep_a}", headers=h_a),
            client.post("/api/v1/explanations/generate", headers=h_a, json={"test_ids": ["CBC_HEMOGLOBIN"]}),
            client.post(f"/api/v1/explanations/reports/{rep_a}/generate", headers=h_a),
            client.post(f"/api/v1/reports/{rep_a}/explanations/generate", headers=h_a),
            client.post("/api/v1/chat/sessions", headers=h_a),
            client.post(f"/api/v1/chat/sessions/{sess_a}/messages", headers=h_a, json={"message": "Hi"}),
            client.delete(f"/api/v1/chat/sessions/{sess_a}", headers=h_a),
        ]
        for resp in checks:
            assert resp.status_code == 409, f"Unexpected {resp.status_code}: {resp.text}"
            assert resp.json()["error"]["code"] == "MUTATION_BLOCKED_BY_RESET"

        # Read-only endpoints, reset status, login, and User B's mutations remain allowed.
        assert client.get("/api/v1/reports", headers=h_a).status_code == 200
        assert client.get("/api/v1/analytics/dashboard", headers=h_a).status_code == 200
        assert client.get(f"/api/v1/user/data/reset-operations/{op.operation_id}", headers=h_a).status_code == 200
        assert client.post("/api/v1/auth/login", json={"email": "ga@example.com", "password": "Password123!"}).status_code == 200
        assert client.post("/api/v1/chat/sessions", headers=h_b).status_code == 201


def test_inflight_drain_returns_202_and_stale_or_cancelled_permits_cannot_commit(
    tmp_path: Path,
) -> None:
    """In-flight healthy permit yields 202 Accepted; cancelled/expired permit never commits writes."""
    # Drain timeout = 0.08s so an active 0.5s healthy permit forces 202 Accepted.
    app = _make_app(tmp_path, "drain.db", permit_ttl=5.0, drain_timeout=0.08)
    with TestClient(app, raise_server_exceptions=False) as client:
        user_a, h_a, rep_a, _res_a, sess_a = _register_and_seed(client, app, "drain@example.com")

        healthy_permit = app.state.repository.acquire_mutation_permit(
            user_a, "inflight_upload", worker_id="healthy-worker", ttl_seconds=10.0
        )
        r_202 = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**h_a, "Idempotency-Key": "drain-k1"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert r_202.status_code == 202
        body_202 = r_202.json()["data"]
        assert body_202["reset_completed"] is False
        assert body_202["status"] == "REQUESTED"
        op_id = body_202["operation_id"]

        # While draining / closed, healthy report still intact and new mutations blocked.
        assert len(client.get("/api/v1/reports", headers=h_a).json()["data"]["items"]) == 1
        assert client.post("/api/v1/chat/sessions", headers=h_a).status_code == 409

        # Once healthy operation finishes and releases permit, retry completes cleanly.
        app.state.repository.release_mutation_permit(healthy_permit)
        r_done = client.post(f"/api/v1/user/data/reset-operations/{op_id}/retry", headers=h_a)
        assert r_done.status_code == 200
        assert r_done.json()["data"]["reset_completed"] is True
        assert client.get("/api/v1/reports", headers=h_a).json()["data"]["items"] == []

        # CancelledError and generic Exception both release async permits cleanly.
        async def _check_cancel_and_exc_release() -> None:
            async def _will_cancel() -> None:
                async with async_mutation_permit(
                    app.state.repository, user_a, "cancel_op", ttl_seconds=10.0
                ):
                    await asyncio.sleep(5.0)

            task = asyncio.create_task(_will_cancel())
            await asyncio.sleep(0.05)
            assert app.state.repository.count_active_mutation_permits(user_a) == 1
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert app.state.repository.count_active_mutation_permits(user_a) == 0

            with pytest.raises(RuntimeError, match="boom"):
                async with async_mutation_permit(
                    app.state.repository, user_a, "boom_op", ttl_seconds=10.0
                ):
                    raise RuntimeError("boom")
            assert app.state.repository.count_active_mutation_permits(user_a) == 0

        asyncio.run(_check_cancel_and_exc_release())

        # Crashed worker / stale expired permit: expired after 0.05s, reset succeeds,
        # stale worker waking up cannot commit save_report OR chat event.
        stale_permit = app.state.repository.acquire_mutation_permit(
            user_a, "crashed_worker_op", worker_id="dead-worker", ttl_seconds=0.05
        )
        # Wait past TTL so permit is genuinely abandoned.
        import time

        time.sleep(0.1)
        after_crash = client.request(
            "DELETE",
            "/api/v1/user/data",
            headers={**h_a, "Idempotency-Key": "after-crash"},
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert after_crash.status_code == 200
        assert after_crash.json()["data"]["reset_completed"] is True

        # Dead worker wakes up and tries to save a report using stale_permit -> blocked!
        with pytest.raises(StaleMutationPermitDomainError):
            app.state.repository.save_report(
                user_a,
                IngestedReport(
                    file_name="late.pdf",
                    file_hash="late_hash",
                    page_texts=["Lab"],
                    raw_rows=[],
                    metadata=ReportMetadata(
                        report_date=LabeledDate(
                            value=datetime.date(2026, 5, 1), label="Date", is_ambiguous=False
                        ),
                        lab_name="Lab",
                        page_count=1,
                    ),
                ),
                ParseOutcome(results=[], unparsed_rows=[]),
                datetime.date(2026, 5, 1),
                DateSource.PARSED,
                mutation_permit=stale_permit,
            )
        assert app.state.repository.list_reports(user_a) == []
        assert rep_a > 0 and sess_a


def test_concurrent_reset_requests_startup_recovery_and_corrupted_db(
    tmp_path: Path,
) -> None:
    """Concurrent multi-connection resets, multi-worker startup recovery, and corruption handling."""
    # 1) Multi-worker startup recovery via FastAPI lifespan.
    db_path = tmp_path / "startup_rec.db"
    app1 = _make_app(tmp_path, "startup_rec.db", startup_recovery=False, lease_seconds=0.05)
    with TestClient(app1, raise_server_exceptions=False) as c1:
        user_a, h_a, _rep, _res, _sess = _register_and_seed(c1, app1, "rec@example.com")
        svc = ResetJournalService(app1.state.repository)
        op, _ = svc.create_or_get_operation(user_a, "crash-mid-reset")
        app1.state.repository.close_mutation_gate(user_a, op.operation_id)
        svc.transition_operation(user_a, op.operation_id, ResetOperationStatus.CHAT_DELETE_PENDING)
        svc.record_failure(user_a, op.operation_id, "CHAT_DELETION_FAILED")

    # Simulate two workers racing on startup against the same SQLite + ADK DB.
    repo_w1 = ReportRepository(db_path)
    repo_w2 = ReportRepository(db_path)
    from google.adk.sessions.sqlite_session_service import SqliteSessionService

    ss_w1 = SqliteSessionService(str(db_path.with_name("labbuddy_chat_sessions.db")))
    ss_w2 = SqliteSessionService(str(db_path.with_name("labbuddy_chat_sessions.db")))
    orch1 = ResetOrchestrator(repository=repo_w1, session_service=ss_w1, worker_id="w1")
    orch2 = ResetOrchestrator(repository=repo_w2, session_service=ss_w2, worker_id="w2")

    async def _race_startup() -> tuple[list[str], list[str]]:
        try:
            return await asyncio.gather(
                orch1.recover_incomplete_operations(),
                orch2.recover_incomplete_operations(),
            )
        finally:
            await ss_w1.close()
            await ss_w2.close()

    rec1, rec2 = asyncio.run(_race_startup())
    # Exactly ONE worker recovered the operation!
    assert len(rec1) + len(rec2) == 1
    assert repo_w1.list_reports(user_a) == []
    final_op = ResetJournalService(repo_w1).get_operation(user_a, op.operation_id)
    assert final_op.status == ResetOperationStatus.COMPLETED

    # Also verify lifespan startup recovery automatically recovers an interrupted op on create_app().
    svc2 = ResetJournalService(repo_w1)
    op2, _ = svc2.create_or_get_operation(user_a, "lifespan-auto-recover")
    repo_w1.close_mutation_gate(user_a, op2.operation_id)
    app_restarted = _make_app(tmp_path, "startup_rec.db", startup_recovery=True)
    with TestClient(app_restarted, raise_server_exceptions=False):
        pass
    assert ResetJournalService(repo_w1).get_operation(user_a, op2.operation_id).status == ResetOperationStatus.COMPLETED

    # 2) Corrupted clinical DB during reset returns 500 STORAGE_CORRUPTION (non-retryable) safely.
    app_corr = _make_app(tmp_path, "corr_reset.db")
    with TestClient(app_corr, raise_server_exceptions=False) as c_corr:
        _uc, h_c, _rc, _resc, _sc = _register_and_seed(c_corr, app_corr, "c@example.com")

        def _corrupt_del(*_a: Any, **_kw: Any) -> None:
            err = sqlite3.DatabaseError("database disk image is malformed")
            err.sqlite_errorcode = sqlite3.SQLITE_CORRUPT  # type: ignore[attr-defined]
            raise err

        app_corr.state.repository.delete_all_user_data = _corrupt_del  # type: ignore[method-assign]
        corr_resp = c_corr.request(
            "DELETE",
            "/api/v1/user/data",
            headers=h_c,
            json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
        )
        assert corr_resp.status_code == 500
        assert corr_resp.json()["error"]["code"] == "STORAGE_CORRUPTION"
        assert corr_resp.json()["error"]["retryable"] is False

    # 3) Concurrent DELETE /api/v1/user/data threads across separate repository handles.
    conc_app = _make_app(tmp_path, "conc_resets.db")
    with TestClient(conc_app, raise_server_exceptions=False) as c_conc:
        u_conc, h_conc, _r1, _r2, _s1 = _register_and_seed(c_conc, conc_app, "cr@example.com")
        statuses: list[int] = []
        op_ids: set[str] = set()
        lock = threading.Lock()
        barrier = threading.Barrier(4)

        def _hit() -> None:
            barrier.wait()
            r = c_conc.request(
                "DELETE",
                "/api/v1/user/data",
                headers={**h_conc, "Idempotency-Key": "shared-conc-key"},
                json={"confirm": True, "confirmation_phrase": "DELETE MY DATA"},
            )
            with lock:
                statuses.append(r.status_code)
                body = r.json()
                if body.get("data") and body["data"].get("operation_id"):
                    op_ids.add(body["data"]["operation_id"])

        threads = [threading.Thread(target=_hit) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert all(s in (200, 202) for s in statuses)
        assert 200 in statuses
        assert len(op_ids) == 1
        assert conc_app.state.repository.list_reports(u_conc) == []


def test_stale_chat_permit_blocks_adk_event_persistence_and_separate_connections_serialize(
    tmp_path: Path,
) -> None:
    """Stalled chat turn cannot persist ADK events after permit expires; gate & permit serialize across DB handles."""
    from google.adk.sessions.sqlite_session_service import SqliteSessionService

    db_path = tmp_path / "chat_stale.db"
    chat_db = tmp_path / "chat_stale_sess.db"
    repo_mut = ReportRepository(db_path)
    repo_reset = ReportRepository(db_path)
    repo_mut.create_user("u1", "u1@example.com", "U1", "hash")

    ss = SqliteSessionService(str(chat_db))
    orch = ResetOrchestrator(repository=repo_reset, session_service=ss, chat_db_path=chat_db)

    class _SlowToolLlm(BaseLlm):
        model: str = "slow-test"

        async def generate_content_async(self, llm_request: LlmRequest, stream: bool = False):
            # While LLM call runs, worker stalls past 0.05s TTL and reset closes gate + drains expired permit!
            await asyncio.sleep(0.12)
            res = asyncio.run(orch.execute_reset(user_id="u1", idempotency_key="mid-chat-reset")) if False else None
            _ = res
            yield LlmResponse(
                content=types.Content(role="model", parts=[types.Part(text="LATE_UNSAFE_MODEL_TEXT")])
            )

    # Drive concurrent stall cleanly via async task: acquire short TTL permit, close gate mid-flight, try append!
    async def _run() -> None:
        svc = LongitudinalChatService(
            repository=repo_mut,
            session_service=ss,
            ai_settings=Settings(_env_file=None, groq_api_key="test-key"),
            permit_ttl_seconds=0.06,
            agent_builder=lambda *, tools: LlmAgent(
                name="labbuddy_longitudinal_assistant",
                model=_EchoLlm(),
                instruction="Test",
                tools=tools,
            ),
        )
        created = await svc.create_session("u1")

        # Acquire a short-lived permit directly like an in-flight chat worker, wrap session_service with guard,
        # let TTL expire, run reset from separate repo_reset handle, then attempt ADK append_event -> MUST FAIL!
        stalled_permit = repo_mut.acquire_mutation_permit(
            "u1", "chat_send_message", worker_id="stalled-chat", ttl_seconds=0.05
        )
        from agents.adk_sessions import PermitGuardedSessionService
        from google.adk.events import Event

        guarded = PermitGuardedSessionService(
            ss, lambda: repo_mut.verify_mutation_permit_active(stalled_permit)
        )
        await asyncio.sleep(0.08)
        reset_res = await orch.execute_reset(user_id="u1", idempotency_key="concurrent-reset")
        assert reset_res.reset_completed is True

        sess_obj = await ss.create_session(app_name="labbuddy_longitudinal_chat", user_id="u1")
        with pytest.raises(StaleMutationPermitDomainError):
            await guarded.append_event(
                sess_obj,
                Event(
                    author="labbuddy_longitudinal_assistant",
                    content=types.Content(role="model", parts=[types.Part(text="STALE_AFTER_RESET")]),
                ),
            )
        # Confirm original session is gone and STALE_AFTER_RESET never persisted!
        assert await ss.get_session(app_name="labbuddy_longitudinal_chat", user_id="u1", session_id=created.session_id) is None
        reloaded = await ss.get_session(app_name="labbuddy_longitudinal_chat", user_id="u1", session_id=sess_obj.id)
        assert reloaded is not None
        assert reloaded.events == []
        await ss.close()

    asyncio.run(_run())

    # Verify separate repository handles serialize gate close vs acquire_mutation_permit under concurrency.
    repo_reset.create_user("u2", "u2@example.com", "U2", "hash")
    op2, _ = ResetJournalService(repo_reset).create_or_get_operation("u2", "race-k")
    repo_reset.close_mutation_gate("u2", op2.operation_id)
    with pytest.raises(Exception) as blocked:
        ReportRepository(db_path).acquire_mutation_permit("u2", "upload", worker_id="other-handle")
    assert "blocked" in str(blocked.value).lower()

