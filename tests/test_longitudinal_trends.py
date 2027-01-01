"""Phase 12 tests: longitudinal database persistence, transitions, APIs, and E2E scenario."""

from __future__ import annotations

import datetime
import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.main import create_app
from database.connection import open_connection
from database.models import DateSource
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.application.analytics_service import AnalyticsService
from services.errors import DuplicateReportError
from services.report_parser import parse_report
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


def _make_ing(
    file_hash: str,
    file_name: str = "lab.pdf",
    lab_name: str = "Metro Lab",
) -> IngestedReport:
    return IngestedReport(
        file_name=file_name,
        file_hash=file_hash,
        page_texts=["Report"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name=lab_name, page_count=1),
    )


def _pr(
    test_id: str,
    name: str,
    value: float | None,
    unit: str,
    unit_norm: str | None,
    low: float | None,
    high: float | None,
    status: ResultStatus,
    value_text: str | None = None,
) -> ParsedResult:
    v_txt = value_text if value_text is not None else (str(value) if value is not None else "")
    ref_txt = f"{low} - {high}" if (low is not None and high is not None) else ""
    rtype = RangeType.TWO_SIDED if (low is not None and high is not None) else RangeType.MISSING
    return ParsedResult(
        original_name=name,
        test_id=test_id,
        canonical_name=name,
        value=value,
        value_text=v_txt,
        unit=unit,
        unit_normalized=unit_norm,
        value_canonical=value,
        reference=ParsedRange(
            range_type=rtype,
            low=low,
            high=high,
            original_text=ref_txt,
        ),
        ref_low_canonical=low,
        ref_high_canonical=high,
        status=status,
        lab_flag="H" if status == ResultStatus.HIGH else ("L" if status == ResultStatus.LOW else ""),
        parse_status=ParseStatus.VERIFIED,
        source=SourceInfo(
            page_number=1,
            position=1,
            method=ExtractionMethod.TEXT_LINE,
            raw_text=f"{name} {v_txt} {unit} {ref_txt}",
        ),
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


def test_db_batch_retrieval_idempotency_backfill_and_rollback(tmp_path: Path) -> None:
    """Verify DB batch history, duplicate protection, rollback, and read-only dashboard calculation."""
    repo = ReportRepository(tmp_path / "longitudinal.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r1_ing = _make_ing("h_dup", "rep1.pdf")
    out1 = ParseOutcome(
        results=[
            _pr("CBC_HEMOGLOBIN", "Hemoglobin", 11.2, "g/dL", "g/dl", 13.0, 17.0, ResultStatus.LOW),
            _pr("CBC_WBC", "Total WBC Count", 6.5, "10^3/uL", "10^3/ul", 4.0, 11.0, ResultStatus.NORMAL),
        ],
        unparsed_rows=[],
    )
    r1_id = repo.save_report("u1", r1_ing, out1, datetime.date(2026, 8, 1), DateSource.PARSED)

    # Duplicate report hash rejected.
    with pytest.raises(DuplicateReportError):
        repo.save_report("u1", r1_ing, out1, datetime.date(2026, 8, 1), DateSource.PARSED)

    # Transaction rollback leaves existing reports untouched.
    conn = open_connection(repo.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute("DELETE FROM reports WHERE id = ?;", (r1_id,))
        conn.rollback()
    finally:
        conn.close()

    # Clear test_profiles and verify AnalyticsService calculates trends read-only without persisting.
    conn = open_connection(repo.db_path)
    try:
        with conn:
            conn.execute("DELETE FROM test_profiles WHERE user_id = 'u1';")
    finally:
        conn.close()

    dash = AnalyticsService(repo).get_dashboard("u1")
    assert dash.total_reports == 1
    assert len(dash.available_trends) == 2
    by_id = {tr.test_id: tr for tr in dash.available_trends}
    assert by_id["CBC_HEMOGLOBIN"].watch_state == "abnormal"
    assert by_id["CBC_WBC"].watch_state == "normal"
    assert repo.get_test_profile("u1", "CBC_HEMOGLOBIN") is None


@pytest.mark.parametrize(
    ("sequence", "expected_statuses"),
    [
        ([(11.2, ResultStatus.LOW), (14.1, ResultStatus.NORMAL)], [ResultStatus.LOW, ResultStatus.NORMAL]),
        ([(11.2, ResultStatus.LOW), (18.0, ResultStatus.HIGH)], [ResultStatus.LOW, ResultStatus.HIGH]),
        ([(18.0, ResultStatus.HIGH), (14.0, ResultStatus.NORMAL)], [ResultStatus.HIGH, ResultStatus.NORMAL]),
        ([(18.0, ResultStatus.HIGH), (11.0, ResultStatus.LOW)], [ResultStatus.HIGH, ResultStatus.LOW]),
        ([(14.0, ResultStatus.NORMAL), (11.2, ResultStatus.LOW)], [ResultStatus.NORMAL, ResultStatus.LOW]),
        ([(14.0, ResultStatus.NORMAL), (18.0, ResultStatus.HIGH)], [ResultStatus.NORMAL, ResultStatus.HIGH]),
        ([(11.2, ResultStatus.LOW), (14.1, ResultStatus.NORMAL), (18.0, ResultStatus.HIGH)], [ResultStatus.LOW, ResultStatus.NORMAL, ResultStatus.HIGH]),
        ([(18.0, ResultStatus.HIGH), (14.0, ResultStatus.NORMAL), (11.2, ResultStatus.LOW)], [ResultStatus.HIGH, ResultStatus.NORMAL, ResultStatus.LOW]),
        ([(11.0, ResultStatus.LOW), (10.8, ResultStatus.LOW), (11.4, ResultStatus.LOW)], [ResultStatus.LOW, ResultStatus.LOW, ResultStatus.LOW]),
        ([(18.1, ResultStatus.HIGH), (18.4, ResultStatus.HIGH), (17.9, ResultStatus.HIGH)], [ResultStatus.HIGH, ResultStatus.HIGH, ResultStatus.HIGH]),
        ([(14.0, ResultStatus.NORMAL), (14.3, ResultStatus.NORMAL), (14.6, ResultStatus.NORMAL)], [ResultStatus.NORMAL, ResultStatus.NORMAL, ResultStatus.NORMAL]),
    ],
)
def test_all_classification_transitions_preserve_complete_history(
    tmp_path: Path,
    sequence: list[tuple[float, ResultStatus]],
    expected_statuses: list[ResultStatus],
) -> None:
    """Every LOW, HIGH, and NORMAL observation is preserved with its independent status."""
    repo = ReportRepository(tmp_path / "transitions.db")
    repo.create_user("u_trans", "ut@example.com", "User Trans", "hash")
    base_date = datetime.date(2026, 8, 1)
    for idx, (val, status) in enumerate(sequence):
        repo.save_report(
            "u_trans",
            _make_ing(f"h_{idx}", f"report_{idx + 1}.pdf"),
            ParseOutcome(
                results=[
                    _pr(
                        "CBC_HEMOGLOBIN",
                        "Hemoglobin",
                        val,
                        "g/dL",
                        "g/dl",
                        13.0,
                        17.0,
                        status,
                    )
                ],
                unparsed_rows=[],
            ),
            base_date + datetime.timedelta(days=30 * idx),
            DateSource.PARSED,
        )
    rebuild_user_memory(repo, "u_trans")
    dash = AnalyticsService(repo).get_dashboard("u_trans")
    hb = next(t for t in dash.available_trends if t.test_id == "CBC_HEMOGLOBIN")
    assert hb.times_seen == len(sequence)
    assert [o.status for o in hb.observations] == expected_statuses
    assert [o.value for o in hb.observations] == [v for v, _ in sequence]
    assert hb.current_status == expected_statuses[-1]
    assert hb.reference_range_consistent is True


def test_out_of_order_same_date_absent_marker_units_and_ranges(tmp_path: Path) -> None:
    """Test out-of-order uploads, same-date retention, absent markers, units, zero prev, and ranges."""
    repo = ReportRepository(tmp_path / "edge.db")
    repo.create_user("u_edge", "ue@example.com", "User Edge", "hash")
    # Upload Nov first, then Aug, then two reports on same Sep date.
    repo.save_report(
        "u_edge",
        _make_ing("nov", "nov.pdf"),
        ParseOutcome(
            results=[
                _pr("CBC_HEMOGLOBIN", "Hemoglobin", 15.0, "g/dL", "g/dl", 13.0, 17.0, ResultStatus.NORMAL),
                _pr("CBC_WBC", "Total WBC Count", 7.0, "10^3/uL", "10^3/ul", 4.0, 11.0, ResultStatus.NORMAL),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 11, 30),
        DateSource.PARSED,
    )
    repo.save_report(
        "u_edge",
        _make_ing("aug", "aug.pdf"),
        ParseOutcome(
            results=[
                _pr("CBC_HEMOGLOBIN", "Hemoglobin", 11.2, "g/dL", "g/dl", 13.0, 17.0, ResultStatus.LOW),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 8, 1),
        DateSource.PARSED,
    )
    repo.save_report(
        "u_edge",
        _make_ing("sep1", "sep_morning.pdf"),
        ParseOutcome(
            results=[
                _pr("CBC_HEMOGLOBIN", "Hemoglobin", 14.1, "g/dL", "g/dl", 13.0, 17.0, ResultStatus.NORMAL),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 9, 15),
        DateSource.PARSED,
    )
    repo.save_report(
        "u_edge",
        _make_ing("sep2", "sep_evening.pdf"),
        ParseOutcome(
            results=[
                _pr("CBC_HEMOGLOBIN", "Hemoglobin", 14.3, "g/dL", "g/dl", 12.0, 16.0, ResultStatus.NORMAL),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 9, 15),
        DateSource.PARSED,
    )
    # Incompatible units + zero previous + qualitative marker.
    repo.save_report(
        "u_edge",
        _make_ing("inc1", "inc1.pdf"),
        ParseOutcome(
            results=[
                _pr("GLUCOSE_FASTING", "Fasting Glucose", 0.0, "mg/dL", "mg/dl", 70.0, 99.0, ResultStatus.LOW),
                _pr("SERUM_IRON", "Serum Iron", 80.0, "ug/dL", "ug/dl", 60.0, 170.0, ResultStatus.NORMAL),
                _pr("VITAMIN_D_25OH", "Vitamin D (25-OH)", None, "", None, None, None, ResultStatus.UNKNOWN, value_text="Reactive"),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 8, 10),
        DateSource.PARSED,
    )
    repo.save_report(
        "u_edge",
        _make_ing("inc2", "inc2.pdf"),
        ParseOutcome(
            results=[
                _pr("GLUCOSE_FASTING", "Fasting Glucose", 95.0, "mg/dL", "mg/dl", 70.0, 99.0, ResultStatus.NORMAL),
                _pr("SERUM_IRON", "Serum Iron", 14.0, "umol/L", "umol/l", 10.0, 30.0, ResultStatus.NORMAL),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 9, 10),
        DateSource.PARSED,
    )
    rebuild_user_memory(repo, "u_edge")

    dash = AnalyticsService(repo).get_dashboard("u_edge")
    trends_by_id = {t.test_id: t for t in dash.available_trends}

    # Hemoglobin sorted Aug -> Sep morning -> Sep evening -> Nov, all 4 retained, varying ranges detected.
    hb = trends_by_id["CBC_HEMOGLOBIN"]
    assert [o.value for o in hb.observations] == [11.2, 14.1, 14.3, 15.0]
    assert hb.reference_range_consistent is False
    assert [o.file_name for o in hb.observations] == [
        "aug.pdf",
        "sep_morning.pdf",
        "sep_evening.pdf",
        "nov.pdf",
    ]

    # Absent marker (CBC_WBC only in Nov) stays unchanged at 1 observation.
    wbc = trends_by_id["CBC_WBC"]
    assert wbc.times_seen == 1

    # Zero previous value computes absolute_change without division-by-zero; percent_change is None.
    glu = trends_by_id["GLUCOSE_FASTING"]
    assert glu.absolute_change == 95.0
    assert glu.percent_change is None

    # Incompatible units flagged cleanly.
    iron = trends_by_id["SERUM_IRON"]
    assert iron.unit_mismatch is True
    assert iron.comparable_change is False
    assert iron.absolute_change is None

    # Qualitative-only test does not get forced into numeric chart trends.
    assert "VITAMIN_D_25OH" not in trends_by_id


def test_dashboard_prioritization_and_e2e_multi_report_upload_scenario(
    tmp_path: Path,
) -> None:
    """12-step E2E scenario: LOW -> NORMAL -> NORMAL Hemoglobin uploads, dashboard charts & persistence."""
    db_path = tmp_path / "e2e_trends.db"
    app = create_app(AppSettings(database_path=str(db_path), environment="test"))
    client = TestClient(app)

    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "trends_e2e@example.com",
            "password": "StrongPassword123!",
            "full_name": "E2E Patient",
        },
    )
    assert reg.status_code == 201
    token = reg.json()["data"]["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # Register second user to verify strict isolation.
    reg2 = client.post(
        "/api/v1/auth/register",
        json={
            "email": "other_user@example.com",
            "password": "StrongPassword123!",
            "full_name": "Other User",
        },
    )
    headers2 = {"Authorization": f"Bearer {reg2.json()['data']['access_token']}"}

    # Report 1: Hemoglobin LOW (11.2 g/dL), RDW-SD HIGH (50.2 fl), WBC NORMAL (6.5).
    p1 = _build_digital_pdf(
        [
            "Metro Lab",
            "Report Date: 01/08/2026",
            "Hemoglobin L 11.2 g/dL 13.0-17.0",
            "RDW-SD H 50.2 fl 39.0-46.0",
            "Total WBC Count 6.5 10^3/uL 4.0-11.0",
        ]
    )
    up1 = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("report1.pdf", p1, "application/pdf")},
    )
    assert up1.status_code == 201

    d1 = client.get("/api/v1/analytics/dashboard", headers=headers).json()["data"]
    by_id1 = {t["test_id"]: t for t in d1["available_trends"]}
    assert by_id1["CBC_HEMOGLOBIN"]["times_seen"] == 1
    assert by_id1["CBC_HEMOGLOBIN"]["current_status"] == "LOW"
    assert [o["status"] for o in by_id1["CBC_HEMOGLOBIN"]["observations"]] == ["LOW"]
    # Priority order: HIGH (RDW-SD) before LOW (Hemoglobin) before NORMAL (WBC).
    assert [t["test_id"] for t in d1["available_trends"]] == [
        "CBC_RDW_SD",
        "CBC_HEMOGLOBIN",
        "CBC_WBC",
    ]

    # Report 2: Hemoglobin NORMAL (14.1 g/dL).
    p2 = _build_digital_pdf(
        [
            "Metro Lab",
            "Report Date: 15/09/2026",
            "Hemoglobin 14.1 g/dL 13.0-17.0",
            "Total WBC Count 6.5 10^3/uL 4.0-11.0",
        ]
    )
    up2 = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("report2.pdf", p2, "application/pdf")},
    )
    assert up2.status_code == 201

    d2 = client.get("/api/v1/analytics/dashboard", headers=headers).json()["data"]
    hb2 = next(t for t in d2["available_trends"] if t["test_id"] == "CBC_HEMOGLOBIN")
    assert hb2["times_seen"] == 2
    assert hb2["current_status"] == "NORMAL"
    assert [o["status"] for o in hb2["observations"]] == ["LOW", "NORMAL"]
    assert [o["value"] for o in hb2["observations"]] == [11.2, 14.1]
    assert hb2["absolute_change"] == 2.9

    # Report 3: Hemoglobin NORMAL (15.0 g/dL).
    p3 = _build_digital_pdf(
        [
            "Metro Lab",
            "Report Date: 30/11/2026",
            "Hemoglobin 15.0 g/dL 13.0-17.0",
        ]
    )
    up3 = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("report3.pdf", p3, "application/pdf")},
    )
    assert up3.status_code == 201

    # Fresh TestClient simulates application restart / page reload.
    fresh_client = TestClient(
        create_app(AppSettings(database_path=str(db_path), environment="test"))
    )
    d3 = fresh_client.get("/api/v1/analytics/dashboard", headers=headers).json()["data"]
    hb3 = next(t for t in d3["available_trends"] if t["test_id"] == "CBC_HEMOGLOBIN")
    assert hb3["times_seen"] == 3
    assert [o["value"] for o in hb3["observations"]] == [11.2, 14.1, 15.0]
    assert [o["status"] for o in hb3["observations"]] == ["LOW", "NORMAL", "NORMAL"]
    assert hb3["lowest_value"] == 11.2
    assert hb3["highest_value"] == 15.0

    # Other user cannot see first user's trends.
    d_other = fresh_client.get("/api/v1/analytics/dashboard", headers=headers2).json()["data"]
    assert d_other["available_trends"] == []
    assert (
        fresh_client.get("/api/v1/analytics/tests/CBC_HEMOGLOBIN", headers=headers2).status_code
        == 404
    )
