"""Task G: API security, IDOR prevention, validation, CORS, and error redaction."""

from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppSettings
from app.main import create_app


def test_all_protected_endpoints_require_authentication(tmp_path: Path) -> None:
    """Protected routes reject unauthenticated callers with 401."""
    client = TestClient(
        create_app(
            AppSettings(database_path=str(tmp_path / "sec.db"), environment="test")
        ),
        raise_server_exceptions=False,
    )
    protected = [
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("GET", "/api/v1/reports"),
        ("GET", "/api/v1/reports/1"),
        ("DELETE", "/api/v1/reports/1"),
        ("POST", "/api/v1/explanations/generate"),
        ("GET", "/api/v1/explanations"),
        ("GET", "/api/v1/explanations/1"),
        ("GET", "/api/v1/explanations/test/CBC_HEMOGLOBIN"),
        ("GET", "/api/v1/analytics/dashboard"),
        ("GET", "/api/v1/analytics/tests"),
        ("GET", "/api/v1/analytics/tests/CBC_HEMOGLOBIN"),
    ]
    for method, path in protected:
        resp = client.request(method, path)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"


def test_pagination_validation_extra_fields_and_cors_headers(tmp_path: Path) -> None:
    """Invalid pagination, extra user_id fields, and untrusted CORS origins are rejected."""
    client = TestClient(
        create_app(
            AppSettings(database_path=str(tmp_path / "val.db"), environment="test")
        ),
        raise_server_exceptions=False,
    )
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "v@example.com", "password": "Password123!", "full_name": "Val"},
    )
    headers = {"Authorization": f"Bearer {reg.json()['data']['access_token']}"}

    # Invalid pagination bounds -> 422
    assert client.get("/api/v1/reports?page=0", headers=headers).status_code == 422
    assert (
        client.get("/api/v1/reports?page_size=500", headers=headers).status_code == 422
    )
    assert client.get("/api/v1/explanations?page=0", headers=headers).status_code == 422

    # Extra user_id field on request body -> rejected by extra="forbid"
    r_extra = client.post(
        "/api/v1/explanations/generate",
        headers=headers,
        json={"user_id": "attacker_id", "test_ids": ["CBC_HEMOGLOBIN"]},
    )
    assert r_extra.status_code == 422

    # Untrusted Origin does not receive Access-Control-Allow-Origin: *
    cors = client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert cors.headers.get("access-control-allow-origin") != "*"
    assert cors.headers.get("access-control-allow-origin") != "https://evil.example.com"
