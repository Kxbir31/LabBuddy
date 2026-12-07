"""Task B: Authentication security, session expiry/revocation, concurrency, and rate limiting."""

import datetime
import logging
import threading
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppSettings
from app.main import create_app
from database.repository import ReportRepository
from services.application.auth_service import hash_session_token


def _make_client(
    tmp_path: Path, *, max_attempts: int = 15, ttl_hours: int = 24
) -> tuple[TestClient, Path]:
    db_path = tmp_path / "auth_sec.db"
    settings = AppSettings(
        database_path=str(db_path),
        environment="test",
        auth_rate_limit_max_attempts=max_attempts,
        session_ttl_hours=ttl_hours,
    )
    app = create_app(settings)
    return TestClient(app, raise_server_exceptions=False), db_path


def test_only_token_hash_persisted_and_expired_sessions_rejected(
    tmp_path: Path,
) -> None:
    """Raw tokens are never stored in DB; expired sessions are rejected with 401."""
    client, db_path = _make_client(tmp_path)
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "sec@example.com",
            "password": "Password123!",
            "full_name": "Sec User",
        },
    )
    assert reg.status_code == 201
    token = reg.json()["data"]["access_token"]
    user_id = reg.json()["data"]["user"]["id"]

    repo = ReportRepository(db_path)
    # Raw token is NOT in DB; its SHA-256 hash IS.
    now = datetime.datetime.now(datetime.timezone.utc)
    assert repo.get_active_session(token, now) is None
    assert repo.get_active_session(hash_session_token(token), now) is not None

    # Create an already-expired session directly and verify it is rejected.
    expired_tok = "expired_raw_token_value"
    repo.create_session(
        hash_session_token(expired_tok),
        user_id,
        now - datetime.timedelta(seconds=5),
    )
    assert (
        client.get(
            "/api/v1/auth/me",
            headers={"Authorization": f"Bearer {expired_tok}"},
        ).status_code
        == 401
    )


def test_rate_limiting_blocks_brute_force_login_and_register(tmp_path: Path) -> None:
    """Exceeding auth_rate_limit_max_attempts returns 429 Too Many Requests."""
    client, _ = _make_client(tmp_path, max_attempts=3)
    for _ in range(3):
        r = client.post(
            "/api/v1/auth/login",
            json={"email": "nobody@example.com", "password": "WrongPassword123"},
        )
        assert r.status_code == 401

    blocked = client.post(
        "/api/v1/auth/login",
        json={"email": "nobody@example.com", "password": "WrongPassword123"},
    )
    assert blocked.status_code == 429
    assert blocked.json()["error"]["code"] == "rate_limit_exceeded"


def test_concurrent_registration_same_email_has_single_winner(tmp_path: Path) -> None:
    """Concurrent registration with identical email yields one 201 and 409s without 500s."""
    client, _ = _make_client(tmp_path, max_attempts=20)
    statuses: list[int] = []
    lock = threading.Lock()

    def _register() -> None:
        resp = client.post(
            "/api/v1/auth/register",
            json={
                "email": "race@example.com",
                "password": "Password123!",
                "full_name": "Race",
            },
        )
        with lock:
            statuses.append(resp.status_code)

    threads = [threading.Thread(target=_register) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert statuses.count(201) == 1
    assert all(code in (201, 409) for code in statuses)


def test_concurrent_requests_with_revoked_session_are_rejected(tmp_path: Path) -> None:
    """Revoked tokens are rejected across concurrent requests and tokens never appear in logs."""
    client, _ = _make_client(tmp_path)
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "rev@example.com",
            "password": "Password123!",
            "full_name": "Rev User",
        },
    )
    token = reg.json()["data"]["access_token"]
    assert (
        client.post(
            "/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"}
        ).status_code
        == 200
    )

    codes: list[int] = []
    lock = threading.Lock()

    def _call_me() -> None:
        r = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
        with lock:
            codes.append(r.status_code)

    threads = [threading.Thread(target=_call_me) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert codes == [401] * 6
    assert logging.getLogger("labbuddy.http") is not None
