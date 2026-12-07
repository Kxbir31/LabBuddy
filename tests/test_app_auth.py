"""Phase 6B tests: registration, login, password hashing, session tokens, logout, isolation."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppSettings
from app.main import create_app
from database.repository import ReportRepository
from services.application.auth_service import hash_password, verify_password


def _make_client(tmp_path: Path) -> tuple[TestClient, Path]:
    db_path = tmp_path / "auth.db"
    settings = AppSettings(database_path=str(db_path), environment="test")
    app = create_app(settings)
    return TestClient(app, raise_server_exceptions=False), db_path


def test_password_hashing_uses_per_user_salt_and_constant_time_verify() -> None:
    """Two hashes of the same password differ and verify accurately."""
    h1 = hash_password("SecurePass123!")
    h2 = hash_password("SecurePass123!")
    assert h1 != h2
    assert h1.startswith("scrypt$")
    assert verify_password("SecurePass123!", h1) is True
    assert verify_password("WrongPass123!", h1) is False
    assert verify_password("SecurePass123!", "invalid-format") is False


def test_register_login_me_and_logout_flow(tmp_path: Path) -> None:
    """Register -> /me -> logout -> rejected -> login -> /me works end-to-end."""
    client, db_path = _make_client(tmp_path)

    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "Alice@Example.com",
            "password": "StrongPassword123",
            "full_name": "Alice Smith",
        },
    )
    assert reg.status_code == 201
    reg_body = reg.json()
    assert reg_body["success"] is True
    token = reg_body["data"]["access_token"]
    user = reg_body["data"]["user"]
    assert user["email"] == "alice@example.com"
    assert "password_hash" not in user
    assert "password" not in user

    # Verify DB does not store plaintext password.
    repo = ReportRepository(db_path)
    stored = repo.get_user_by_email("alice@example.com")
    assert stored is not None
    assert stored.password_hash != "StrongPassword123"

    # Duplicate email fails with 409.
    dup = client.post(
        "/api/v1/auth/register",
        json={
            "email": "alice@example.com",
            "password": "AnotherPassword123",
            "full_name": "Alice Two",
        },
    )
    assert dup.status_code == 409

    # /me succeeds with bearer token.
    me = client.get("/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["data"]["email"] == "alice@example.com"
    assert "password_hash" not in me.json()["data"]

    # Logout invalidates token.
    out = client.post(
        "/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"}
    )
    assert out.status_code == 200
    me_after = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert me_after.status_code == 401

    # Invalid password fails with 401; valid login returns fresh token.
    bad_login = client.post(
        "/api/v1/auth/login",
        json={"email": "alice@example.com", "password": "WrongPassword123"},
    )
    assert bad_login.status_code == 401

    good_login = client.post(
        "/api/v1/auth/login",
        json={"email": "alice@example.com", "password": "StrongPassword123"},
    )
    assert good_login.status_code == 200
    new_token = good_login.json()["data"]["access_token"]
    assert new_token != token
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": f"Bearer {new_token}"}
        ).status_code
        == 200
    )


def test_unauthenticated_me_returns_401(tmp_path: Path) -> None:
    """Missing or malformed Authorization header returns 401."""
    client, _ = _make_client(tmp_path)
    assert client.get("/api/v1/auth/me").status_code == 401
    assert (
        client.get(
            "/api/v1/auth/me", headers={"Authorization": "Bearer invalid"}
        ).status_code
        == 401
    )
