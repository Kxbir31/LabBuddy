"""Task D: Report ingestion reliability, memory-rebuild rollback, temp cleanup, and concurrency."""

import io
import tempfile
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.main import create_app
from services.application import report_service


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _setup(tmp_path: Path) -> tuple[TestClient, str, str]:
    settings = AppSettings(
        database_path=str(tmp_path / "ingest.db"), environment="test"
    )
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    r1 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "i1@example.com",
            "password": "Password123!",
            "full_name": "I One",
        },
    )
    r2 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "i2@example.com",
            "password": "Password123!",
            "full_name": "I Two",
        },
    )
    return client, r1.json()["data"]["access_token"], r2.json()["data"]["access_token"]


def test_memory_rebuild_failure_rolls_back_persisted_report_and_cleans_temp_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If rebuild_user_memory fails after save_report, the report is rolled back cleanly."""
    client, tok1, _ = _setup(tmp_path)
    pdf = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
        ]
    )

    temp_dir = tmp_path / "tmp_uploads"
    temp_dir.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp_dir))

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("simulated memory rebuild failure")

    monkeypatch.setattr(report_service, "rebuild_user_memory", _boom)

    resp = client.post(
        "/api/v1/reports/upload",
        headers={"Authorization": f"Bearer {tok1}"},
        files={"file": ("fail.pdf", pdf, "application/pdf")},
    )
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "processing_error"

    # No partial report remains persisted and temp file was cleaned up.
    reports = client.get(
        "/api/v1/reports", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["data"]["items"]
    assert reports == []
    assert list(temp_dir.iterdir()) == []


def test_concurrent_same_and_cross_user_pdf_uploads(tmp_path: Path) -> None:
    """Concurrent same-user duplicate uploads yield one 201 and 409s; cross-user succeeds."""
    client, tok1, tok2 = _setup(tmp_path)
    pdf_a = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 10/01/2026",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
        ]
    )
    pdf_b = _build_digital_pdf(
        [
            "City Diagnostics Lab",
            "Report Date: 15/01/2026",
            "Hemoglobin 13.8 g/dL 13.0 - 17.0",
        ]
    )

    u1_same_codes: list[int] = []
    u2_codes: list[int] = []
    lock = threading.Lock()

    def _upload(tok: str, fname: str, payload: bytes, sink: list[int]) -> None:
        r = client.post(
            "/api/v1/reports/upload",
            headers={"Authorization": f"Bearer {tok}"},
            files={"file": (fname, payload, "application/pdf")},
        )
        with lock:
            sink.append(r.status_code)

    threads = [
        threading.Thread(target=_upload, args=(tok1, "a1.pdf", pdf_a, u1_same_codes)),
        threading.Thread(target=_upload, args=(tok1, "a2.pdf", pdf_a, u1_same_codes)),
        threading.Thread(target=_upload, args=(tok1, "a3.pdf", pdf_a, u1_same_codes)),
        threading.Thread(target=_upload, args=(tok2, "u2_a.pdf", pdf_a, u2_codes)),
        threading.Thread(target=_upload, args=(tok2, "u2_b.pdf", pdf_b, u2_codes)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert u1_same_codes.count(201) == 1
    assert all(c in (201, 409) for c in u1_same_codes)
    assert u2_codes == [201, 201]
