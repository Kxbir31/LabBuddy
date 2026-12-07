"""Phase 6F tests: dashboard metrics, longitudinal comparisons, unit safety, and isolation."""

import datetime
import io
from pathlib import Path

from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.main import create_app
from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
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
from services.schemas import IngestedReport, ReportMetadata


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _setup(tmp_path: Path) -> tuple[TestClient, Path, str, str]:
    db_path = tmp_path / "analytics.db"
    settings = AppSettings(database_path=str(db_path), environment="test")
    client = TestClient(create_app(settings), raise_server_exceptions=False)
    r1 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "a1@example.com",
            "password": "Password123!",
            "full_name": "A One",
        },
    )
    r2 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "a2@example.com",
            "password": "Password123!",
            "full_name": "A Two",
        },
    )
    return (
        client,
        db_path,
        r1.json()["data"]["access_token"],
        r2.json()["data"]["access_token"],
    )


def test_dashboard_and_longitudinal_comparison_with_date_filter_and_irregular_intervals(
    tmp_path: Path,
) -> None:
    """Dashboard & analytics compute accurate differences, irregular intervals, and date filters."""
    client, _, tok1, tok2 = _setup(tmp_path)

    # Empty dashboard first.
    empty_dash = client.get(
        "/api/v1/analytics/dashboard", headers={"Authorization": f"Bearer {tok1}"}
    )
    assert empty_dash.status_code == 200
    assert empty_dash.json()["data"]["total_reports"] == 0
    assert "health_score" not in empty_dash.json()["data"]

    # Upload 3 reports with irregular intervals (5 days, then 45 days).
    for fname, date_str, val in [
        ("r1.pdf", "01/01/2026", "14.0"),
        ("r2.pdf", "06/01/2026", "13.5"),
        ("r3.pdf", "20/02/2026", "12.0"),
    ]:
        pdf = _build_digital_pdf(
            [
                "City Diagnostics Lab",
                f"Report Date: {date_str}",
                f"Hemoglobin {val} g/dL 13.0 - 17.0",
            ]
        )
        res = client.post(
            "/api/v1/reports/upload",
            headers={"Authorization": f"Bearer {tok1}"},
            files={"file": (fname, pdf, "application/pdf")},
        )
        assert res.status_code == 201

    dash = client.get(
        "/api/v1/analytics/dashboard", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["data"]
    assert dash["total_reports"] == 3
    assert dash["tracked_tests_count"] == 1
    assert len(dash["latest_abnormal_results"]) == 1
    assert dash["latest_abnormal_results"][0]["status"] == "LOW"

    analytics = client.get(
        "/api/v1/analytics/tests/CBC_HEMOGLOBIN",
        headers={"Authorization": f"Bearer {tok1}"},
    ).json()["data"]
    assert analytics["missing_history"] is False
    assert analytics["unit_mismatch"] is False
    assert analytics["irregular_intervals"] is True
    assert len(analytics["measurements"]) == 3
    assert analytics["comparison"]["comparable"] is True
    assert analytics["comparison"]["previous_value"] == 13.5
    assert analytics["comparison"]["latest_value"] == 12.0
    assert analytics["comparison"]["absolute_difference"] == -1.5
    assert analytics["comparison"]["days_between"] == 45

    # Date filter yielding 1 point sets missing_history=True.
    filtered = client.get(
        "/api/v1/analytics/tests/CBC_HEMOGLOBIN?start_date=2026-02-01",
        headers={"Authorization": f"Bearer {tok1}"},
    ).json()["data"]
    assert len(filtered["measurements"]) == 1
    assert filtered["missing_history"] is True
    assert filtered["comparison"] is None

    # User 2 cannot view User 1's test history.
    u2_res = client.get(
        "/api/v1/analytics/tests/CBC_HEMOGLOBIN",
        headers={"Authorization": f"Bearer {tok2}"},
    )
    assert u2_res.status_code == 404


def test_unit_mismatch_prevents_numeric_comparison(tmp_path: Path) -> None:
    """Incompatible canonical units are never combined into a numeric difference."""
    client, db_path, tok1, _ = _setup(tmp_path)
    user_id = client.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {tok1}"}
    ).json()["data"]["id"]

    repo = ReportRepository(db_path)

    def _save(
        file_hash: str, dt: datetime.date, val: float, unit: str, norm_unit: str
    ) -> None:
        ingested = IngestedReport(
            file_name=f"{file_hash}.pdf",
            file_hash=file_hash,
            page_texts=["text"],
            raw_rows=[],
            metadata=ReportMetadata(report_date=None, lab_name="Lab", page_count=1),
        )
        outcome = ParseOutcome(
            results=[
                ParsedResult(
                    original_name="Hemoglobin",
                    test_id="CBC_HEMOGLOBIN",
                    canonical_name="Hemoglobin",
                    value=val,
                    value_text=str(val),
                    unit=unit,
                    unit_normalized=norm_unit,
                    value_canonical=val,
                    reference=ParsedRange(
                        original_text="13-17",
                        range_type=RangeType.TWO_SIDED,
                        low=13.0,
                        high=17.0,
                    ),
                    ref_low_canonical=13.0,
                    ref_high_canonical=17.0,
                    status=ResultStatus.NORMAL,
                    parse_status=ParseStatus.VERIFIED,
                    source=SourceInfo(
                        page_number=1,
                        position=1,
                        method=ExtractionMethod.TEXT_LINE,
                        raw_text="hb",
                    ),
                )
            ],
            unparsed_rows=[],
        )
        repo.save_report(user_id, ingested, outcome, dt, DateSource.USER_CONFIRMED)

    _save("h1", datetime.date(2026, 1, 1), 14.0, "g/dL", "g/dl")
    _save("h2", datetime.date(2026, 2, 1), 140.0, "g/L", "g/l")
    rebuild_user_memory(repo, user_id)

    resp = client.get(
        "/api/v1/analytics/tests/CBC_HEMOGLOBIN",
        headers={"Authorization": f"Bearer {tok1}"},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["unit_mismatch"] is True
    assert data["comparison"]["comparable"] is False
    assert data["comparison"]["absolute_difference"] is None
