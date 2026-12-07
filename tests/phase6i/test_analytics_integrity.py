"""Task F: Analytics integrity, exclusions, deletions, unverified rows, UNKNOWN, and isolation."""

import datetime
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import AppSettings
from app.main import create_app
from database.models import DateSource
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


def _save_result(
    client: TestClient,
    user_id: str,
    file_hash: str,
    dt: datetime.date,
    test_id: str,
    val: float,
    status: ResultStatus,
    parse_status: ParseStatus = ParseStatus.VERIFIED,
    ref_type: RangeType = RangeType.TWO_SIDED,
    low: float | None = 13.0,
    high: float | None = 17.0,
) -> int:
    repo = client.app.state.repository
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
                original_name=test_id,
                test_id=test_id,
                canonical_name=test_id,
                value=val,
                value_text=str(val),
                unit="g/dL",
                unit_normalized="g/dl",
                value_canonical=val,
                reference=ParsedRange(
                    original_text="13-17" if ref_type == RangeType.TWO_SIDED else "",
                    range_type=ref_type,
                    low=low,
                    high=high,
                ),
                ref_low_canonical=low,
                ref_high_canonical=high,
                status=status,
                parse_status=parse_status,
                source=SourceInfo(
                    page_number=1,
                    position=1,
                    method=ExtractionMethod.TEXT_LINE,
                    raw_text="row",
                ),
            )
        ],
        unparsed_rows=[],
    )
    rid = repo.save_report(user_id, ingested, outcome, dt, DateSource.USER_CONFIRMED)
    rebuild_user_memory(repo, user_id)
    return rid


def test_excluded_deleted_unverified_and_unrelated_tests_do_not_contaminate_analytics(
    tmp_path: Path,
) -> None:
    """Excluded, deleted, unverified, and unrelated tests never pollute test analytics."""
    app = create_app(
        AppSettings(database_path=str(tmp_path / "an_int.db"), environment="test")
    )
    client = TestClient(app, raise_server_exceptions=False)
    reg = client.post(
        "/api/v1/auth/register",
        json={"email": "an@example.com", "password": "Password123!", "full_name": "An"},
    )
    tok = reg.json()["data"]["access_token"]
    uid = reg.json()["data"]["user"]["id"]
    headers = {"Authorization": f"Bearer {tok}"}

    r1 = _save_result(
        client,
        uid,
        "h1",
        datetime.date(2026, 1, 1),
        "CBC_HEMOGLOBIN",
        14.0,
        ResultStatus.NORMAL,
    )
    r2 = _save_result(
        client,
        uid,
        "h2",
        datetime.date(2026, 1, 15),
        "CBC_HEMOGLOBIN",
        15.0,
        ResultStatus.NORMAL,
    )
    _save_result(
        client,
        uid,
        "h3",
        datetime.date(2026, 2, 1),
        "CBC_HEMOGLOBIN",
        99.0,
        ResultStatus.HIGH,
        parse_status=ParseStatus.NEEDS_REVIEW,
    )
    _save_result(
        client,
        uid,
        "h4",
        datetime.date(2026, 2, 10),
        "CBC_WBC",
        7.0,
        ResultStatus.NORMAL,
        low=4.0,
        high=11.0,
    )
    r5 = _save_result(
        client,
        uid,
        "h5",
        datetime.date(2026, 2, 20),
        "CBC_HEMOGLOBIN",
        12.0,
        ResultStatus.LOW,
    )

    # Exclude r2 and delete r5 -> only r1 remains in Hemoglobin analytics.
    assert (
        client.patch(
            f"/api/v1/reports/{r2}/exclude", headers=headers, json={"excluded": True}
        ).status_code
        == 200
    )
    assert client.delete(f"/api/v1/reports/{r5}", headers=headers).status_code == 200

    an = client.get("/api/v1/analytics/tests/CBC_HEMOGLOBIN", headers=headers).json()[
        "data"
    ]
    assert len(an["measurements"]) == 1
    assert an["measurements"][0]["report_id"] == r1
    assert an["measurements"][0]["value"] == 14.0
    assert an["missing_history"] is True


def test_unknown_status_with_missing_range_is_never_marked_normal(
    tmp_path: Path,
) -> None:
    """UNKNOWN results with missing reference ranges stay UNKNOWN and never enter abnormal list."""
    app = create_app(
        AppSettings(database_path=str(tmp_path / "unk.db"), environment="test")
    )
    client = TestClient(app, raise_server_exceptions=False)
    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "unk@example.com",
            "password": "Password123!",
            "full_name": "Unk",
        },
    )
    tok = reg.json()["data"]["access_token"]
    uid = reg.json()["data"]["user"]["id"]
    headers = {"Authorization": f"Bearer {tok}"}

    _save_result(
        client,
        uid,
        "h_unk",
        datetime.date(2026, 1, 10),
        "CBC_HEMOGLOBIN",
        14.0,
        ResultStatus.UNKNOWN,
        ref_type=RangeType.MISSING,
        low=None,
        high=None,
    )
    dash = client.get("/api/v1/analytics/dashboard", headers=headers).json()["data"]
    assert dash["latest_abnormal_results"] == []
    assert dash["recently_updated_tests"][0]["status"] == "UNKNOWN"
