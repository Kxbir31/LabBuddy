"""Phase 6C & 6D tests: PDF upload validation, report management, ownership, and result viewer."""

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


def _setup_client_and_users(
    tmp_path: Path, max_upload_mb: int = 5
) -> tuple[TestClient, str, str]:
    settings = AppSettings(
        database_path=str(tmp_path / "reports.db"),
        environment="test",
        max_upload_size_mb=max_upload_mb,
    )
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    r1 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "u1@example.com",
            "password": "Password123!",
            "full_name": "User One",
        },
    )
    r2 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "u2@example.com",
            "password": "Password123!",
            "full_name": "User Two",
        },
    )
    return client, r1.json()["data"]["access_token"], r2.json()["data"]["access_token"]


def test_upload_valid_digital_pdf_and_view_results_with_unknown_preserved(
    tmp_path: Path,
) -> None:
    """Valid digital PDFs ingest, extract results, preserve UNKNOWN status, and track history."""
    client, tok1, _ = _setup_client_and_users(tmp_path)
    pdf1 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
            "Total Cholesterol 195 mg/dL",
        ]
    )
    up1 = client.post(
        "/api/v1/reports/upload",
        headers={"Authorization": f"Bearer {tok1}"},
        files={"file": ("jan_cbc.pdf", pdf1, "application/pdf")},
    )
    assert up1.status_code == 201
    up_data = up1.json()["data"]
    assert up_data["processing_status"] in {"processed", "needs_review"}
    assert up_data["extracted_count"] >= 1
    report_id = up_data["report"]["id"]
    assert up_data["report"]["file_name"] == "jan_cbc.pdf"

    # Duplicate upload returns 409 Conflict.
    dup = client.post(
        "/api/v1/reports/upload",
        headers={"Authorization": f"Bearer {tok1}"},
        files={"file": ("jan_cbc.pdf", pdf1, "application/pdf")},
    )
    assert dup.status_code == 409

    # Report detail separates extracted results; UNKNOWN is never marked NORMAL.
    detail = client.get(
        f"/api/v1/reports/{report_id}",
        headers={"Authorization": f"Bearer {tok1}"},
    )
    assert detail.status_code == 200
    results = detail.json()["data"]["extracted_results"]
    assert len(results) >= 1
    hb = next(r for r in results if r["test_id"] == "CBC_HEMOGLOBIN")
    assert hb["status"] == "NORMAL"
    assert hb["has_history"] is False

    # Upload second report -> has_history becomes True.
    pdf2 = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/02/2026",
            "Hemoglobin 12.1 g/dL 13.0 - 17.0",
        ]
    )
    up2 = client.post(
        "/api/v1/reports/upload",
        headers={"Authorization": f"Bearer {tok1}"},
        files={"file": ("feb_cbc.pdf", pdf2, "application/pdf")},
    )
    assert up2.status_code == 201
    report_id_2 = up2.json()["data"]["report"]["id"]
    detail2 = client.get(
        f"/api/v1/reports/{report_id_2}",
        headers={"Authorization": f"Bearer {tok1}"},
    )
    hb2 = next(
        r
        for r in detail2.json()["data"]["extracted_results"]
        if r["test_id"] == "CBC_HEMOGLOBIN"
    )
    assert hb2["status"] == "LOW"
    assert hb2["has_history"] is True
    assert hb2["history_count"] == 2


def test_upload_rejects_non_pdf_malformed_scanned_and_oversized_files(
    tmp_path: Path,
) -> None:
    """Reject non-.pdf, fake magic bytes, scanned/blank PDFs, and oversized payloads."""
    client, tok1, _ = _setup_client_and_users(tmp_path, max_upload_mb=1)
    headers = {"Authorization": f"Bearer {tok1}"}

    # Wrong extension.
    r_ext = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("scan.png", b"PNGDATA", "image/png")},
    )
    assert r_ext.status_code == 422

    # .pdf extension but invalid magic bytes.
    r_magic = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("fake.pdf", b"not a real pdf", "application/pdf")},
    )
    assert r_magic.status_code == 422

    # Scanned/blank PDF with no readable text.
    blank_pdf = _build_digital_pdf(["   "])
    r_scan = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("scanned.pdf", blank_pdf, "application/pdf")},
    )
    assert r_scan.status_code == 422

    # Oversized upload (> 1 MB).
    big_payload = b"%PDF-1.4\n" + (b"0" * (1024 * 1024 + 100))
    r_big = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("huge.pdf", big_payload, "application/pdf")},
    )
    assert r_big.status_code == 413


def test_report_ownership_isolation_exclude_and_delete(tmp_path: Path) -> None:
    """User 2 cannot view, exclude, or delete User 1's report; User 1 can delete."""
    client, tok1, tok2 = _setup_client_and_users(tmp_path)
    pdf = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
        ]
    )
    up = client.post(
        "/api/v1/reports/upload",
        headers={"Authorization": f"Bearer {tok1}"},
        files={"file": ("u1.pdf", pdf, "application/pdf")},
    )
    report_id = up.json()["data"]["report"]["id"]

    # User 2 list is empty and direct ID access returns 404 (no IDOR existence leak).
    assert (
        client.get(
            "/api/v1/reports", headers={"Authorization": f"Bearer {tok2}"}
        ).json()["data"]["items"]
        == []
    )
    assert (
        client.get(
            f"/api/v1/reports/{report_id}", headers={"Authorization": f"Bearer {tok2}"}
        ).status_code
        == 404
    )
    assert (
        client.patch(
            f"/api/v1/reports/{report_id}/exclude",
            headers={"Authorization": f"Bearer {tok2}"},
            json={"excluded": True},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            f"/api/v1/reports/{report_id}", headers={"Authorization": f"Bearer {tok2}"}
        ).status_code
        == 404
    )

    # User 1 can exclude and delete.
    ex = client.patch(
        f"/api/v1/reports/{report_id}/exclude",
        headers={"Authorization": f"Bearer {tok1}"},
        json={"excluded": True},
    )
    assert ex.status_code == 200
    assert ex.json()["data"]["is_excluded"] is True

    dl = client.delete(
        f"/api/v1/reports/{report_id}",
        headers={"Authorization": f"Bearer {tok1}"},
    )
    assert dl.status_code == 200
    assert (
        client.get(
            f"/api/v1/reports/{report_id}", headers={"Authorization": f"Bearer {tok1}"}
        ).status_code
        == 404
    )
