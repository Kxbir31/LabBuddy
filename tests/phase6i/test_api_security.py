"""Task G: API security, IDOR prevention, validation, CORS, and error redaction."""

import io
from pathlib import Path

from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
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


def test_all_protected_endpoints_require_authentication(tmp_path: Path) -> None:
    """Protected routes (core, Day 3A, Day 3C, and user deletion) reject unauthenticated callers with 401."""
    client = TestClient(
        create_app(
            AppSettings(database_path=str(tmp_path / "sec.db"), environment="test")
        ),
        raise_server_exceptions=False,
    )
    protected = [
        ("GET", "/api/v1/auth/me"),
        ("POST", "/api/v1/auth/logout"),
        ("DELETE", "/api/v1/user/data"),
        ("POST", "/api/v1/reports/upload"),
        ("GET", "/api/v1/reports"),
        ("GET", "/api/v1/reports/review/queue"),
        ("GET", "/api/v1/reports/parameters/search"),
        ("GET", "/api/v1/reports/review/events"),
        ("GET", "/api/v1/reports/1/review"),
        ("POST", "/api/v1/reports/1/results/1/resolve"),
        ("GET", "/api/v1/reports/1"),
        ("PATCH", "/api/v1/reports/1/exclude"),
        ("DELETE", "/api/v1/reports/1"),
        ("POST", "/api/v1/explanations/generate"),
        ("GET", "/api/v1/explanations"),
        ("GET", "/api/v1/explanations/reports"),
        ("GET", "/api/v1/explanations/1"),
        ("GET", "/api/v1/explanations/test/CBC_HEMOGLOBIN"),
        ("POST", "/api/v1/explanations/reports/1/generate"),
        ("GET", "/api/v1/analytics/dashboard"),
        ("GET", "/api/v1/analytics/tests"),
        ("GET", "/api/v1/analytics/tests/CBC_HEMOGLOBIN"),
        ("POST", "/api/v1/chat/sessions"),
        ("GET", "/api/v1/chat/sessions"),
        ("GET", "/api/v1/chat/sessions/sess-1"),
        ("POST", "/api/v1/chat/sessions/sess-1/messages"),
        ("DELETE", "/api/v1/chat/sessions/sess-1"),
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


def test_cross_user_idor_isolation_across_reports_review_chat_and_analytics(
    tmp_path: Path,
) -> None:
    """User A cannot read, mutate, resolve, delete, or query User B's resources."""
    client = TestClient(
        create_app(
            AppSettings(database_path=str(tmp_path / "idor.db"), environment="test")
        ),
        raise_server_exceptions=False,
    )
    reg_a = client.post(
        "/api/v1/auth/register",
        json={"email": "usera@example.com", "password": "Password123!", "full_name": "User A"},
    )
    reg_b = client.post(
        "/api/v1/auth/register",
        json={"email": "userb@example.com", "password": "Password123!", "full_name": "User B"},
    )
    headers_a = {"Authorization": f"Bearer {reg_a.json()['data']['access_token']}"}
    headers_b = {"Authorization": f"Bearer {reg_b.json()['data']['access_token']}"}

    # User B uploads a report with one verified parameter and one unmapped parameter.
    pdf_b = _build_digital_pdf(
        [
            "Metro Pathology Lab",
            "Report Date: 2026-03-10",
            "Hemoglobin 13.8 g/dL 13.0 - 17.0",
            "Mystery Biomarker X 42.0 units 10 - 50",
        ]
    )
    up_b = client.post(
        "/api/v1/reports/upload",
        headers=headers_b,
        files={"file": ("b_report.pdf", pdf_b, "application/pdf")},
    )
    assert up_b.status_code == 201
    b_report_id = up_b.json()["data"]["report"]["id"]

    # Retrieve User B's unresolved result ID via User B's review detail.
    b_review = client.get(f"/api/v1/reports/{b_report_id}/review", headers=headers_b)
    assert b_review.status_code == 200
    b_items = b_review.json()["data"]["items"]
    assert len(b_items) >= 1
    b_result_id = b_items[0]["result_id"]

    # User B creates an ADK chat session.
    b_sess_resp = client.post("/api/v1/chat/sessions", headers=headers_b)
    assert b_sess_resp.status_code == 201
    b_session_id = b_sess_resp.json()["data"]["session_id"]

    # Cross-user report & review isolation (all return HTTP 404).
    assert client.get(f"/api/v1/reports/{b_report_id}", headers=headers_a).status_code == 404
    assert (
        client.patch(
            f"/api/v1/reports/{b_report_id}/exclude",
            headers=headers_a,
            json={"excluded": True},
        ).status_code
        == 404
    )
    assert client.delete(f"/api/v1/reports/{b_report_id}", headers=headers_a).status_code == 404
    assert (
        client.get(f"/api/v1/reports/{b_report_id}/review", headers=headers_a).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/reports/review/queue?report_id={b_report_id}",
            headers=headers_a,
        ).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/reports/{b_report_id}/results/{b_result_id}/resolve",
            headers=headers_a,
            json={"parameter_id": "CBC_HEMOGLOBIN", "reviewer_note": "hijack"},
        ).status_code
        == 404
    )
    assert (
        client.get(
            f"/api/v1/reports/review/events?report_id={b_report_id}",
            headers=headers_a,
        ).status_code
        == 404
    )
    assert (
        client.get("/api/v1/reports/review/events", headers=headers_a).json()["data"]
        == []
    )

    # Cross-user chat session isolation (all return HTTP 404).
    assert (
        client.get(f"/api/v1/chat/sessions/{b_session_id}", headers=headers_a).status_code
        == 404
    )
    assert (
        client.post(
            f"/api/v1/chat/sessions/{b_session_id}/messages",
            headers=headers_a,
            json={"message": "Show my hemoglobin"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/v1/chat/sessions/{b_session_id}", headers=headers_a
        ).status_code
        == 404
    )
    # Confirm User B still owns both report and chat session.
    assert client.get(f"/api/v1/chat/sessions/{b_session_id}", headers=headers_b).status_code == 200
    assert client.get(f"/api/v1/reports/{b_report_id}", headers=headers_b).status_code == 200

    # Cross-user analytics isolation: User A sees zero reports/observations.
    dash_a = client.get("/api/v1/analytics/dashboard", headers=headers_a).json()["data"]
    assert dash_a["total_reports"] == 0
    assert dash_a["tracked_tests_count"] == 0
    assert (
        client.get("/api/v1/analytics/tests", headers=headers_a).json()["data"] == []
    )
    assert (
        client.get(
            "/api/v1/analytics/tests/CBC_HEMOGLOBIN", headers=headers_a
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/api/v1/analytics/tests/CBC_HEMOGLOBIN", headers=headers_b
        ).status_code
        == 200
    )
