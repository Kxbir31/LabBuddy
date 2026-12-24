"""Phase 2B regression tests for standardized API errors and upload cleanup reliability."""

import asyncio
import io
import logging
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from agents.adk_sessions import get_trusted_model_event_ids
from agents.explanation_agent import MissingGroqApiKeyError
from agents.llm_reliability import classify_llm_error
from agents.longitudinal_chat_agent import CHAT_APP_NAME
from app.config import AppSettings
from app.exceptions import (
    ProcessingError,
    ProviderBadRequestError,
    ProviderConfigurationError,
    ProviderRateLimitError,
    ProviderTimeoutError,
    ProviderUnavailableError,
    StorageBusyError,
    StorageCorruptionError,
    StorageUnavailableError,
    classify_sqlite_error,
)
from app.main import create_app


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _create_authed_client(tmp_path: Path, name: str = "p2b.db") -> tuple[TestClient, Any, dict[str, str]]:
    app = create_app(
        AppSettings(_env_file=None, database_path=str(tmp_path / name), environment="test")
    )
    client = TestClient(app, raise_server_exceptions=False)
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": f"{name}@example.com", "password": "Password123!", "full_name": "Phase TwoB"},
    )
    token = reg.json()["data"]["access_token"]
    return client, app, {"Authorization": f"Bearer {token}"}


def _upload_sample_report(client: TestClient, headers: dict[str, str], date_str: str = "2026-04-10") -> int:
    pdf = _build_digital_pdf(
        [
            "Metro Pathology Lab",
            f"Report Date: {date_str}",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
        ]
    )
    resp = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": (f"report_{date_str}.pdf", pdf, "application/pdf")},
    )
    assert resp.status_code == 201
    return int(resp.json()["data"]["report"]["id"])


def test_sqlite_error_classification_distinguishes_transient_corruption_and_bugs() -> None:
    """Busy/I/O map to 503 retryable, corruption to 500 non-retryable, bugs to None (generic 500)."""
    busy = classify_sqlite_error(sqlite3.OperationalError("database is locked"))
    assert isinstance(busy, StorageBusyError)
    assert busy.status_code == 503
    assert busy.error_code == "STORAGE_BUSY"
    assert busy.retryable is True

    io_err = classify_sqlite_error(sqlite3.OperationalError("disk I/O error"))
    assert isinstance(io_err, StorageUnavailableError)
    assert io_err.status_code == 503
    assert io_err.error_code == "STORAGE_UNAVAILABLE"
    assert io_err.retryable is True

    cant_open = classify_sqlite_error(sqlite3.OperationalError("unable to open database file"))
    assert isinstance(cant_open, StorageUnavailableError)
    assert cant_open.status_code == 503
    assert cant_open.retryable is True

    corrupt = classify_sqlite_error(sqlite3.DatabaseError("database disk image is malformed"))
    assert isinstance(corrupt, StorageCorruptionError)
    assert corrupt.status_code == 500
    assert corrupt.error_code == "STORAGE_CORRUPTION"
    assert corrupt.retryable is False

    # Programming/schema mistakes must NOT be classified as retryable storage outages.
    assert classify_sqlite_error(sqlite3.OperationalError("no such column: bad_col")) is None
    assert classify_sqlite_error(sqlite3.ProgrammingError("bad binding")) is None


def test_llm_error_classification_maps_provider_categories_safely() -> None:
    """Provider errors classify cleanly and never expose raw upstream messages or user 401."""
    import httpx
    import litellm

    dummy_req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    rl_resp = httpx.Response(429, headers={"Retry-After": "12"}, request=dummy_req)

    auth_err = classify_llm_error(
        litellm.AuthenticationError(
            message="Invalid API key gsk_SECRET_LEAK",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
        )
    )
    assert isinstance(auth_err, ProviderConfigurationError)
    assert auth_err.status_code == 503
    assert auth_err.error_code == "PROVIDER_MISCONFIGURED"
    assert auth_err.retryable is False
    assert "SECRET_LEAK" not in auth_err.message

    rate_err = classify_llm_error(
        litellm.RateLimitError(
            message="rate limit reached secret detail",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
            response=rl_resp,
        )
    )
    assert isinstance(rate_err, ProviderRateLimitError)
    assert rate_err.status_code == 503
    assert rate_err.error_code == "PROVIDER_RATE_LIMITED"
    assert rate_err.retryable is True
    assert rate_err.retry_after_seconds == 12.0
    assert "secret detail" not in rate_err.message

    timeout_err = classify_llm_error(
        litellm.Timeout(
            message="timeout reading body",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
        )
    )
    assert isinstance(timeout_err, ProviderTimeoutError)
    assert timeout_err.status_code == 503
    assert timeout_err.error_code == "PROVIDER_TIMEOUT"
    assert timeout_err.retryable is True

    outage_err = classify_llm_error(
        litellm.ServiceUnavailableError(
            message="upstream 503 body",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
        )
    )
    assert isinstance(outage_err, ProviderUnavailableError)
    assert outage_err.status_code == 503
    assert outage_err.error_code == "PROVIDER_UNAVAILABLE"
    assert outage_err.retryable is True

    bad_req = classify_llm_error(
        litellm.BadRequestError(
            message="bad prompt payload",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
        )
    )
    assert isinstance(bad_req, ProviderBadRequestError)
    assert bad_req.status_code == 502
    assert bad_req.error_code == "PROVIDER_REQUEST_FAILED"
    assert bad_req.retryable is False


def test_http_envelope_for_storage_busy_corruption_invalid_and_unexpected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP error envelope preserves legacy keys and adds code, message, retryable."""
    client, app, headers = _create_authed_client(tmp_path, "env.db")

    # 1) Invalid input -> 422 non-retryable, legacy + new fields present.
    bad_val = client.get("/api/v1/reports?page=0", headers=headers)
    assert bad_val.status_code == 422
    v_body = bad_val.json()
    assert v_body["success"] is False
    assert v_body["message"] == "Invalid request data."
    assert v_body["error"]["code"] == "validation_error"
    assert v_body["error"]["detail"]
    assert v_body["error"]["message"] == "Invalid request data."
    assert v_body["error"]["retryable"] is False

    # 2) Database busy during upload -> 503 STORAGE_BUSY retryable (NOT 422).
    pdf = _build_digital_pdf(["City Lab", "Report Date: 2026-04-01", "Hemoglobin 14.0 g/dL 13.0-17.0"])
    orig_save = app.state.repository.save_report

    def _busy_save(*_a: Any, **_kw: Any) -> int:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(app.state.repository, "save_report", _busy_save)
    busy_resp = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("busy.pdf", pdf, "application/pdf")},
    )
    assert busy_resp.status_code == 503
    b_err = busy_resp.json()["error"]
    assert b_err["code"] == "STORAGE_BUSY"
    assert b_err["retryable"] is True
    assert "locked" not in busy_resp.text.lower()

    # 3) Storage corruption -> 500 STORAGE_CORRUPTION non-retryable.
    def _corrupt_list(*_a: Any, **_kw: Any) -> Any:
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(app.state.repository, "save_report", orig_save)
    monkeypatch.setattr(app.state.repository, "list_reports_paginated_with_counts", _corrupt_list)
    corr_resp = client.get("/api/v1/reports", headers=headers)
    assert corr_resp.status_code == 500
    assert corr_resp.json()["error"]["code"] == "STORAGE_CORRUPTION"
    assert corr_resp.json()["error"]["retryable"] is False
    assert "malformed" not in corr_resp.text.lower()

    # 4) Unexpected programming exception -> safe generic 500 internal_error.
    def _boom_list(*_a: Any, **_kw: Any) -> Any:
        raise RuntimeError("SELECT secret FROM users WHERE id=1 /tmp/secret.db")

    monkeypatch.setattr(app.state.repository, "list_reports_paginated_with_counts", _boom_list)
    boom_resp = client.get("/api/v1/reports", headers=headers)
    assert boom_resp.status_code == 500
    boom_err = boom_resp.json()["error"]
    assert boom_err["code"] == "internal_error"
    assert boom_err["retryable"] is False
    assert "SELECT secret" not in boom_resp.text
    assert "/tmp/secret.db" not in boom_resp.text


def test_upload_temp_cleanup_success_failure_after_commit_and_failure_after_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cleanup failure after commit never causes false failure; after error never masks root cause."""
    client, _app, headers = _create_authed_client(tmp_path, "cleanup.db")
    temp_dir = tmp_path / "tmp_uploads"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))

    # Case 1: Normal upload cleans up temp file and returns 201.
    pdf1 = _build_digital_pdf(["City Lab", "Report Date: 2026-04-01", "Hemoglobin 14.1 g/dL 13.0-17.0"])
    r1 = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("ok1.pdf", pdf1, "application/pdf")},
    )
    assert r1.status_code == 201
    assert list(temp_dir.iterdir()) == []

    # Case 2: unlink raises OSError AFTER commit -> still returns 201, sanitized warning, no path leaked.
    orig_unlink = Path.unlink

    def _fail_unlink_temp(self: Path, missing_ok: bool = False) -> None:
        if self.parent == temp_dir and self.name.startswith("labbuddy_"):
            raise PermissionError(f"locked {self}")
        orig_unlink(self, missing_ok=missing_ok)

    pdf2 = _build_digital_pdf(["City Lab", "Report Date: 2026-04-02", "Hemoglobin 14.3 g/dL 13.0-17.0"])
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="services.application.report_service"):
        monkeypatch.setattr(Path, "unlink", _fail_unlink_temp)
        r2 = client.post(
            "/api/v1/reports/upload",
            headers=headers,
            files={"file": ("ok2.pdf", pdf2, "application/pdf")},
        )
    assert r2.status_code == 201
    assert r2.json()["success"] is True
    assert any("cleanup failed" in rec.message.lower() for rec in caplog.records)
    assert str(temp_dir) not in "\n".join(rec.message for rec in caplog.records)

    # DB actually has 2 committed reports; retrying ok2.pdf yields 409 duplicate (no false failure retry).
    assert len(client.get("/api/v1/reports", headers=headers).json()["data"]["items"]) == 2
    r2_retry = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("ok2.pdf", pdf2, "application/pdf")},
    )
    assert r2_retry.status_code == 409

    # Case 3: unlink raises OSError AFTER earlier processing failure -> original error preserved!
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="services.application.report_service"):
        r3 = client.post(
            "/api/v1/reports/upload",
            headers=headers,
            files={"file": ("corrupt.pdf", b"not a real pdf", "application/pdf")},
        )
    assert r3.status_code == 422
    assert r3.json()["error"]["code"] == "processing_error"
    assert str(temp_dir) not in r3.text
    assert str(temp_dir) not in "\n".join(rec.message for rec in caplog.records)
    assert len(client.get("/api/v1/reports", headers=headers).json()["data"]["items"]) == 2

    monkeypatch.setattr(Path, "unlink", orig_unlink)


def test_chat_provider_errors_and_trust_storage_failure_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Chat HTTP maps timeout/rate-limit/auth/empty/storage failures cleanly and stays fail-closed."""
    import litellm
    import httpx
    import services.application.chat_service as chat_mod

    client, app, headers = _create_authed_client(tmp_path, "chat_err.db")
    sess_id = client.post("/api/v1/chat/sessions", headers=headers).json()["data"]["session_id"]

    # 1) Timeout -> 503 PROVIDER_TIMEOUT retryable.
    async def _timeout_turn(**_kw: Any) -> Any:
        raise asyncio.TimeoutError("raw timeout detail")

    monkeypatch.setattr(chat_mod, "run_chat_turn", _timeout_turn)
    r_to = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hi"})
    assert r_to.status_code == 503
    assert r_to.json()["error"]["code"] == "PROVIDER_TIMEOUT"
    assert r_to.json()["error"]["retryable"] is True
    assert "raw timeout detail" not in r_to.text

    # 2) Upstream 429 -> 503 PROVIDER_RATE_LIMITED with Retry-After header (distinct from app 429).
    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    rl_resp = httpx.Response(429, headers={"Retry-After": "7"}, request=req)

    async def _rl_turn(**_kw: Any) -> Any:
        raise litellm.RateLimitError(
            message="secret rate body",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
            response=rl_resp,
        )

    monkeypatch.setattr(chat_mod, "run_chat_turn", _rl_turn)
    r_rl = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hi"})
    assert r_rl.status_code == 503
    assert r_rl.json()["error"]["code"] == "PROVIDER_RATE_LIMITED"
    assert r_rl.json()["error"]["retryable"] is True
    assert r_rl.json()["error"]["retry_after_seconds"] == 7.0
    assert r_rl.headers.get("retry-after") == "7"
    assert "secret rate body" not in r_rl.text

    # 3) Provider authentication error -> 503 PROVIDER_MISCONFIGURED (never user HTTP 401!).
    async def _auth_turn(**_kw: Any) -> Any:
        raise litellm.AuthenticationError(
            message="gsk_DO_NOT_LEAK",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
        )

    monkeypatch.setattr(chat_mod, "run_chat_turn", _auth_turn)
    r_auth = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hi"})
    assert r_auth.status_code == 503
    assert r_auth.json()["error"]["code"] == "PROVIDER_MISCONFIGURED"
    assert r_auth.json()["error"]["retryable"] is False
    assert "DO_NOT_LEAK" not in r_auth.text

    # 4) Provider outage (503) -> 503 PROVIDER_UNAVAILABLE, never empty 200 success.
    async def _outage_turn(**_kw: Any) -> Any:
        raise litellm.ServiceUnavailableError(
            message="upstream down",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
        )

    monkeypatch.setattr(chat_mod, "run_chat_turn", _outage_turn)
    r_out = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hi"})
    assert r_out.status_code == 503
    assert r_out.json()["error"]["code"] == "PROVIDER_UNAVAILABLE"
    assert r_out.json()["error"]["retryable"] is True

    # 5) Empty model reply -> 422 EMPTY_MODEL_RESPONSE (never 200 empty success).
    async def _empty_turn(**_kw: Any) -> Any:
        return "", []

    monkeypatch.setattr(chat_mod, "run_chat_turn", _empty_turn)
    r_emp = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hi"})
    assert r_emp.status_code == 422
    assert r_emp.json()["error"]["code"] == "EMPTY_MODEL_RESPONSE"
    assert r_emp.json()["error"]["retryable"] is False

    # 6) Storage busy during trust-state append -> 503 STORAGE_BUSY, fail-closed (nothing trusted).
    from google.adk.events import Event
    from google.genai import types

    async def _valid_persisted_turn(**kwargs: Any) -> Any:
        ss = kwargs["session_service"]
        uid = kwargs["user_id"]
        sid = kwargs["session_id"]
        sink = kwargs["validated_reply_sink"]
        from agents.longitudinal_chat_agent import ReplyFragment, ValidatedReply

        cur = await ss.get_session(app_name=CHAT_APP_NAME, user_id=uid, session_id=sid)
        assert cur is not None
        await ss.append_event(
            cur, Event(author="user", content=types.Content(role="user", parts=[types.Part(text="Hello")]))
        )
        ev = await ss.append_event(
            cur,
            Event(
                author="labbuddy_longitudinal_assistant",
                content=types.Content(role="model", parts=[types.Part(text="Hello! How can I help?")]),
            ),
        )
        sink.append(
            ValidatedReply(
                text="Hello! How can I help?",
                fragments=(ReplyFragment(event_id=ev.id, text="Hello! How can I help?"),),
            )
        )
        return "Hello! How can I help?", []

    orig_append = app.state.chat_session_service.append_event

    async def _busy_system_append(session: Any, event: Any) -> Any:
        if event.author == "system":
            raise sqlite3.OperationalError("database is locked")
        return await orig_append(session, event)

    monkeypatch.setattr(chat_mod, "run_chat_turn", _valid_persisted_turn)
    monkeypatch.setattr(app.state.chat_session_service, "append_event", _busy_system_append)
    r_trust = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hello"})
    assert r_trust.status_code == 503
    assert r_trust.json()["error"]["code"] == "STORAGE_BUSY"
    assert r_trust.json()["error"]["retryable"] is True

    me_id = client.get("/api/v1/auth/me", headers=headers).json()["data"]["id"]
    raw_sess = asyncio.run(
        app.state.chat_session_service.get_session(
            app_name=CHAT_APP_NAME, user_id=me_id, session_id=sess_id
        )
    )
    assert raw_sess is not None
    assert get_trusted_model_event_ids(raw_sess.state) == set()


def test_explanation_missing_key_storage_busy_and_fallback_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Explanation missing key -> 503 (never 401), DB busy -> 503, AI failure -> verified fallback only."""
    import services.application.explanation_app_service as exp_mod
    import agents.explanation_pipeline as pipe_mod
    from agents.explanation_agent import ExplanationApiError

    client, _app, headers = _create_authed_client(tmp_path, "exp_err.db")
    report_id = _upload_sample_report(client, headers)

    # 1) Missing provider API key -> 503 PROVIDER_MISCONFIGURED (never user HTTP 401), nothing persisted.
    def _missing_key(*_a: Any, **_kw: Any) -> Any:
        raise MissingGroqApiKeyError("GROQ_API_KEY missing")

    monkeypatch.setattr(exp_mod, "run_report_explanation", _missing_key)
    r_key = client.post(f"/api/v1/explanations/reports/{report_id}/generate", headers=headers)
    assert r_key.status_code == 503
    assert r_key.json()["error"]["code"] == "PROVIDER_MISCONFIGURED"
    assert r_key.json()["error"]["retryable"] is False
    assert (
        client.get(f"/api/v1/explanations/reports/{report_id}", headers=headers).json()["data"][
            "explanation_history"
        ]
        == []
    )

    # 2) Storage busy during explanation generation -> 503 STORAGE_BUSY (NOT 422).
    def _busy_exp(*_a: Any, **_kw: Any) -> Any:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(exp_mod, "run_report_explanation", _busy_exp)
    r_busy = client.post(f"/api/v1/explanations/reports/{report_id}/generate", headers=headers)
    assert r_busy.status_code == 503
    assert r_busy.json()["error"]["code"] == "STORAGE_BUSY"
    assert r_busy.json()["error"]["retryable"] is True

    # 3) Provider failure inside pipeline -> safe DETERMINISTIC_FALLBACK (no fabricated AI text).
    monkeypatch.undo()
    monkeypatch.setattr(
        pipe_mod,
        "generate_explanation",
        lambda *_a, **_kw: (_ for _ in ()).throw(ExplanationApiError("upstream 503")),
    )
    r_fb = client.post(f"/api/v1/explanations/reports/{report_id}/generate", headers=headers)
    assert r_fb.status_code == 200
    fb_data = r_fb.json()["data"]
    assert fb_data["source"] == "DETERMINISTIC_FALLBACK"
    assert any("14.2" in f["narrative"] for f in fb_data["findings"])
    assert "upstream 503" not in fb_data["summary_text"]
    assert "upstream 503" not in str(fb_data["findings"])
    assert isinstance(ProcessingError("x"), ProcessingError)


# ---------------------------------------------------------------------------
# Phase 2B.1 regression tests — Retry-After, rate-limit policy & SQLite codes
# ---------------------------------------------------------------------------


def _exc_with_retry_after(value: str, *, use_response: bool = False) -> Exception:
    class _HeaderError(Exception):
        pass

    err = _HeaderError("upstream limit")
    if use_response:
        class _Resp:
            headers = {"Retry-After": value}

        err.response = _Resp()  # type: ignore[attr-defined]
    else:
        err.headers = {"RETRY-AFTER": value}  # type: ignore[attr-defined]
    return err


def test_retry_after_parsing_delta_http_date_and_invalid_values() -> None:
    """Retry-After parses delta-seconds & HTTP-date deterministically and rejects NaN/Inf/bad dates."""
    import datetime

    from agents.llm_reliability import extract_retry_after_seconds

    fixed_now = datetime.datetime(2026, 12, 24, 12, 0, 0, tzinfo=datetime.timezone.utc)

    # Numeric delta-seconds
    assert extract_retry_after_seconds(_exc_with_retry_after("30"), max_delay=60.0, now=fixed_now) == 30.0
    assert extract_retry_after_seconds(_exc_with_retry_after("12.3", use_response=True), max_delay=60.0, now=fixed_now) == 12.3
    # Excessively large numeric clamped to max_delay
    assert extract_retry_after_seconds(_exc_with_retry_after("9999"), max_delay=60.0, now=fixed_now) == 60.0
    # Negative finite numeric clamped to 0.0
    assert extract_retry_after_seconds(_exc_with_retry_after("-5"), max_delay=60.0, now=fixed_now) == 0.0

    # HTTP-date in the future (+45s) and beyond max_delay (+300s -> clamped to 60.0)
    assert (
        extract_retry_after_seconds(
            _exc_with_retry_after("Thu, 24 Dec 2026 12:00:45 GMT"),
            max_delay=60.0,
            now=fixed_now,
        )
        == 45.0
    )
    assert (
        extract_retry_after_seconds(
            _exc_with_retry_after("Thu, 24 Dec 2026 12:05:00 GMT"),
            max_delay=60.0,
            now=fixed_now,
        )
        == 60.0
    )
    # HTTP-date in the past -> 0.0
    assert (
        extract_retry_after_seconds(
            _exc_with_retry_after("Thu, 24 Dec 2026 11:59:10 GMT"),
            max_delay=60.0,
            now=fixed_now,
        )
        == 0.0
    )

    # Invalid dates and non-finite numeric values rejected (None)
    for bad in ("not-a-date", "NaN", "nan", "inf", "+inf", "-inf", "Infinity", "-Infinity", ""):
        assert extract_retry_after_seconds(_exc_with_retry_after(bad), max_delay=60.0, now=fixed_now) is None


def test_app_rate_limit_vs_upstream_provider_rate_limit_and_header_consistency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """App rate limit returns 429; upstream throttling returns 503 with consistent Retry-After."""
    import httpx
    import litellm
    import services.application.chat_service as chat_mod
    from app.exceptions import _build_app_error_response, sanitize_retry_after_seconds

    # 1) NaN/Inf/negative values sanitized before JSON/header serialization.
    assert sanitize_retry_after_seconds(float("nan")) is None
    assert sanitize_retry_after_seconds(float("inf")) is None
    assert sanitize_retry_after_seconds(float("-inf")) is None
    assert sanitize_retry_after_seconds(-10.0) == 0.0

    bad_exc = ProviderRateLimitError("throttled", retry_after_seconds=float("nan"))
    assert bad_exc.retry_after_seconds is None
    bad_resp = _build_app_error_response(bad_exc)
    assert "retry-after" not in {k.lower() for k in bad_resp.headers}

    # 2) App-level rate limiting returns HTTP 429 (distinct from upstream 503).
    app = create_app(
        AppSettings(
            _env_file=None,
            database_path=str(tmp_path / "rl_policy.db"),
            environment="test",
            auth_rate_limit_max_attempts=2,
        )
    )
    client = TestClient(app, raise_server_exceptions=False)
    for _ in range(2):
        client.post(
            "/api/v1/auth/login",
            json={"email": "x@example.com", "password": "WrongPassword123"},
        )
    app_rl = client.post(
        "/api/v1/auth/login",
        json={"email": "x@example.com", "password": "WrongPassword123"},
    )
    assert app_rl.status_code == 429
    assert app_rl.json()["error"]["retryable"] is True

    # 3) Upstream Groq throttling with fractional delta-seconds returns 503 PROVIDER_RATE_LIMITED
    #    with consistent JSON retry_after_seconds and ceil HTTP Retry-After header.
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "rl_user@example.com", "password": "Password123!", "full_name": "RL User"},
    )
    headers = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}
    sess_id = client.post("/api/v1/chat/sessions", headers=headers).json()["data"]["session_id"]

    req = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    rl_http = httpx.Response(429, headers={"Retry-After": "12.3"}, request=req)

    async def _rl_turn(**_kw: Any) -> Any:
        raise litellm.RateLimitError(
            message="upstream quota",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
            response=rl_http,
        )

    monkeypatch.setattr(chat_mod, "run_chat_turn", _rl_turn)
    up_rl = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hi"})
    assert up_rl.status_code == 503
    assert up_rl.json()["error"]["code"] == "PROVIDER_RATE_LIMITED"
    assert up_rl.json()["error"]["retryable"] is True
    assert up_rl.json()["error"]["retry_after_seconds"] == 12.3
    assert up_rl.headers.get("retry-after") == "13"

    # 4) Upstream 429 with invalid Retry-After (NaN) produces valid JSON and omits Retry-After header.
    nan_http = httpx.Response(429, headers={"Retry-After": "NaN"}, request=req)

    async def _nan_rl_turn(**_kw: Any) -> Any:
        raise litellm.RateLimitError(
            message="upstream quota",
            llm_provider="groq",
            model="groq/llama-3.3-70b-versatile",
            response=nan_http,
        )

    monkeypatch.setattr(chat_mod, "run_chat_turn", _nan_rl_turn)
    up_nan = client.post(f"/api/v1/chat/sessions/{sess_id}/messages", headers=headers, json={"message": "Hi"})
    assert up_nan.status_code == 503
    assert up_nan.json()["error"]["code"] == "PROVIDER_RATE_LIMITED"
    assert up_nan.json()["error"]["retry_after_seconds"] is None
    assert "retry-after" not in {k.lower() for k in up_nan.headers}


def test_sqlite_classification_prefers_numeric_and_extended_codes() -> None:
    """Numeric primary/extended SQLite codes govern; message fallback applies only without metadata."""
    # Primary and extended codes (including real sqlite_errorcode attributes).
    cases: list[tuple[int, type[Any], str, bool]] = [
        (sqlite3.SQLITE_BUSY, StorageBusyError, "STORAGE_BUSY", True),
        (sqlite3.SQLITE_BUSY_TIMEOUT, StorageBusyError, "STORAGE_BUSY", True),
        (sqlite3.SQLITE_LOCKED, StorageBusyError, "STORAGE_BUSY", True),
        (sqlite3.SQLITE_LOCKED_SHAREDCACHE, StorageBusyError, "STORAGE_BUSY", True),
        (sqlite3.SQLITE_IOERR, StorageUnavailableError, "STORAGE_UNAVAILABLE", True),
        (sqlite3.SQLITE_IOERR_READ, StorageUnavailableError, "STORAGE_UNAVAILABLE", True),
        (sqlite3.SQLITE_FULL, StorageUnavailableError, "STORAGE_UNAVAILABLE", True),
        (sqlite3.SQLITE_CANTOPEN_ISDIR, StorageUnavailableError, "STORAGE_UNAVAILABLE", True),
        (sqlite3.SQLITE_READONLY_RECOVERY, StorageUnavailableError, "STORAGE_UNAVAILABLE", True),
        (sqlite3.SQLITE_CORRUPT, StorageCorruptionError, "STORAGE_CORRUPTION", False),
        (sqlite3.SQLITE_CORRUPT_INDEX, StorageCorruptionError, "STORAGE_CORRUPTION", False),
        (sqlite3.SQLITE_NOTADB, StorageCorruptionError, "STORAGE_CORRUPTION", False),
    ]
    for code, expected_cls, expected_code, expected_retryable in cases:
        err = sqlite3.OperationalError("generic text")
        err.sqlite_errorcode = code
        classified = classify_sqlite_error(err)
        assert isinstance(classified, expected_cls), f"code={code}"
        assert classified.error_code == expected_code
        assert classified.retryable is expected_retryable

    # Code metadata takes precedence over misleading message text (no fallback when code is set).
    prog_err = sqlite3.OperationalError("no such column: locked_at")
    prog_err.sqlite_errorcode = sqlite3.SQLITE_ERROR
    assert classify_sqlite_error(prog_err) is None

    # Integrity violations always return None so service-level conflict handlers handle duplicates.
    int_err = sqlite3.IntegrityError("UNIQUE constraint failed")
    int_err.sqlite_errorcode = sqlite3.SQLITE_CONSTRAINT_UNIQUE
    assert classify_sqlite_error(int_err) is None

    # sqlite_errorname works when sqlite_errorcode is absent.
    name_err = sqlite3.OperationalError("opaque")
    name_err.sqlite_errorname = "SQLITE_IOERR_FSYNC"
    classified_name = classify_sqlite_error(name_err)
    assert isinstance(classified_name, StorageUnavailableError)
    assert classified_name.error_code == "STORAGE_UNAVAILABLE"

    # Message fallback works strictly when neither code nor errorname metadata is present.
    assert isinstance(classify_sqlite_error(sqlite3.OperationalError("database is locked")), StorageBusyError)
    assert classify_sqlite_error(sqlite3.OperationalError("syntax error near SELECT")) is None
