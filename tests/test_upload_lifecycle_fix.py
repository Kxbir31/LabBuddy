"""Regression tests for upload lifecycle, MissedTestHint serialization, date handling, and isolation."""

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.main import create_app
from services.application import report_service


def _build_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _setup(tmp_path: Path) -> tuple[TestClient, dict[str, str], dict[str, str]]:
    app = create_app(AppSettings(database_path=str(tmp_path / "upfix.db"), environment="test"))
    client = TestClient(app, raise_server_exceptions=False)
    t1 = client.post(
        "/api/v1/auth/register",
        json={"email": "u1@example.com", "password": "Password123!", "full_name": "U1"},
    ).json()["data"]["access_token"]
    t2 = client.post(
        "/api/v1/auth/register",
        json={"email": "u2@example.com", "password": "Password123!", "full_name": "U2"},
    ).json()["data"]["access_token"]
    return client, {"Authorization": f"Bearer {t1}"}, {"Authorization": f"Bearer {t2}"}


def test_upload_with_possibly_missed_tests_returns_201_and_persists_cleanly(
    tmp_path: Path,
) -> None:
    """PDFs containing unparsed catalog alias mentions serialize cleanly as 201 (not 500)."""
    client, h1, h2 = _setup(tmp_path)
    pdf = _build_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
            "Note: Fasting Glucose test was not ordered.",
        ]
    )
    resp = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("lab_with_note.pdf", pdf, "application/pdf")},
    )
    assert resp.status_code == 201
    body = resp.json()
    assert body["success"] is True
    data = body["data"]
    assert data["processing_status"] == "needs_review"
    assert data["extracted_count"] == 1
    assert "fasting glucose" in data["possibly_missed_tests"]
    report_id = data["report"]["id"]
    assert data["report"]["report_date"] == "2026-01-10"

    # Persisted in DB and accessible to User 1, isolated from User 2.
    detail = client.get(f"/api/v1/reports/{report_id}", headers=h1)
    assert detail.status_code == 200
    assert len(detail.json()["data"]["extracted_results"]) == 1
    assert client.get(f"/api/v1/reports/{report_id}", headers=h2).status_code == 404

    # Duplicate upload returns 409 Conflict without creating a second report.
    dup = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("lab_with_note.pdf", pdf, "application/pdf")},
    )
    assert dup.status_code == 409
    assert len(client.get("/api/v1/reports", headers=h1).json()["data"]["items"]) == 1


def test_upload_date_override_missing_date_and_invalid_date_handling(
    tmp_path: Path,
) -> None:
    """ISO date overrides work; missing or invalid dates fail safely without persisting."""
    client, h1, _ = _setup(tmp_path)

    # Valid ISO override overrides PDF date.
    pdf_with_date = _build_pdf(
        ["City Lab", "Report Date: 10/01/2026", "Hemoglobin 14.0 g/dL 13.0-17.0"]
    )
    r_ok = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("override.pdf", pdf_with_date, "application/pdf")},
        data={"report_date": "2026-02-15"},
    )
    assert r_ok.status_code == 201
    assert r_ok.json()["data"]["report"]["report_date"] == "2026-02-15"
    assert r_ok.json()["data"]["report"]["date_source"] == "user_confirmed"

    # Invalid date string -> 422 without persisting.
    pdf_other = _build_pdf(
        ["City Lab", "Report Date: 12/01/2026", "Hemoglobin 13.8 g/dL 13.0-17.0"]
    )
    r_bad_date = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("bad_date.pdf", pdf_other, "application/pdf")},
        data={"report_date": "15-99-2026"},
    )
    assert r_bad_date.status_code == 422
    assert len(client.get("/api/v1/reports", headers=h1).json()["data"]["items"]) == 1

    # PDF without detectable date and no override -> 422 without persisting.
    pdf_no_date = _build_pdf(["City Lab", "Hemoglobin 13.8 g/dL 13.0-17.0"])
    r_no_date = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("no_date.pdf", pdf_no_date, "application/pdf")},
    )
    assert r_no_date.status_code == 422
    assert len(client.get("/api/v1/reports", headers=h1).json()["data"]["items"]) == 1


def test_upload_post_persistence_failure_rolls_back_and_existing_reports_stay_intact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed secondary rebuild rolls back the new upload while preserving existing reports."""
    client, h1, _ = _setup(tmp_path)
    pdf1 = _build_pdf(["City Lab", "Report Date: 10/01/2026", "Hemoglobin 14.0 g/dL 13.0-17.0"])
    assert (
        client.post(
            "/api/v1/reports/upload",
            headers=h1,
            files={"file": ("first.pdf", pdf1, "application/pdf")},
        ).status_code
        == 201
    )

    monkeypatch.setattr(
        report_service,
        "rebuild_user_memory",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    pdf2 = _build_pdf(["City Lab", "Report Date: 10/02/2026", "Hemoglobin 13.5 g/dL 13.0-17.0"])
    r_fail = client.post(
        "/api/v1/reports/upload",
        headers=h1,
        files={"file": ("second.pdf", pdf2, "application/pdf")},
    )
    assert r_fail.status_code == 422
    items = client.get("/api/v1/reports", headers=h1).json()["data"]["items"]
    assert len(items) == 1
    assert items[0]["file_name"] == "first.pdf"


def test_frontend_upload_handler_contract_and_double_submit_guard() -> None:
    """Verify React UploadPage/UploadZone use uploading guard, read result.report.id, and isolate upload errors."""
    src_dir = Path(__file__).resolve().parents[1] / "frontend" / "src"
    upload_page = (src_dir / "pages" / "UploadPage.tsx").read_text(encoding="utf-8")
    upload_zone = (src_dir / "components" / "UploadZone.tsx").read_text(encoding="utf-8")
    assert "if (uploading) return;" in upload_page
    assert "if (uploading) return;" in upload_zone
    assert "result.report.id" in upload_page
    assert "result.report.file_name" in upload_page
    assert "result.extracted_count" in upload_page
    assert "disabled={uploading}" in upload_zone
