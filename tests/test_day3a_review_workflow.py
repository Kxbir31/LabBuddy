"""Comprehensive Day 3A tests: v2->v3 migration, review repository, validation, memory, and API."""

import datetime
import io
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

from app.config import AppSettings
from app.main import create_app
from database.connection import open_connection
from database.migrations import _migrate_v2_to_v3, ensure_schema_and_migrate
from database.models import DateSource, ParameterRegistryEntry
from database.repository import ReportRepository
from services.errors import (
    InvalidParameterError,
    ReportNotFoundError,
    ResultResolutionConflictError,
)
from services.result_schemas import (
    REASON_AMBIGUOUS_TEST_NAME,
    REASON_IMPLAUSIBLE_VALUE,
    REASON_LAB_FLAG_DISAGREES,
    REASON_MISSING_RANGE,
    REASON_MISSING_UNIT,
    REASON_UNIT_NOT_RECOGNIZED,
    REASON_UNMAPPED_TEST_NAME,
    REASON_UNPARSEABLE_RANGE,
    ExtractionMethod,
    ParsedRange,
    ParsedResult,
    ParseOutcome,
    ParseStatus,
    RangeType,
    ResultStatus,
    SourceInfo,
)
from services.schemas import IngestedReport, LabeledDate, ReportMetadata


def _ingested(file_hash: str, name: str = "r.pdf") -> IngestedReport:
    return IngestedReport(
        file_name=name,
        file_hash=file_hash,
        page_texts=["Report"],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=LabeledDate(
                value=datetime.date(2026, 5, 1), label="Date", is_ambiguous=False
            ),
            lab_name="City Lab",
            page_count=1,
        ),
    )


def _raw_result(
    *,
    original_name: str = "Unknown Hb",
    parameter_id: str | None = None,
    value: float | None = 14.0,
    value_text: str = "14.0",
    unit: str = "g/dL",
    ref_low: float | None = 13.0,
    ref_high: float | None = 17.0,
    ref_type: RangeType = RangeType.TWO_SIDED,
    ref_text: str = "13.0 - 17.0",
    status: ResultStatus = ResultStatus.NORMAL,
    lab_flag: str = "",
    parse_status: ParseStatus = ParseStatus.NEEDS_REVIEW,
    reasons: list[str] | None = None,
) -> ParsedResult:
    return ParsedResult(
        original_name=original_name,
        test_id=parameter_id,
        canonical_name="Hemoglobin" if parameter_id else None,
        value=value,
        value_text=value_text,
        unit=unit,
        unit_normalized="g/dL" if parameter_id else None,
        value_canonical=value if parameter_id else None,
        reference=ParsedRange(
            low=ref_low,
            high=ref_high,
            range_type=ref_type,
            original_text=ref_text,
        ),
        ref_low_canonical=ref_low if parameter_id else None,
        ref_high_canonical=ref_high if parameter_id else None,
        status=status,
        lab_flag=lab_flag,
        parse_status=parse_status,
        review_reasons=reasons if reasons is not None else [REASON_UNMAPPED_TEST_NAME],
        source=SourceInfo(
            page_number=1,
            position=1,
            method=ExtractionMethod.TABLE,
            raw_text=f"{original_name} | {value_text} | {unit}",
        ),
    )


def test_v3_fresh_migration_triggers_and_cascade(tmp_path: Path) -> None:
    """Fresh DB starts at v3; review_events enforces result-report match, append-only, and cascade."""
    db_path = tmp_path / "v3_fresh.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    repo.create_user("u2", "u2@example.com", "U2", "hash")

    r1 = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_raw_result()], unparsed_rows=[]),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
        processing_status="needs_review",
    )
    r2 = repo.save_report(
        "u2",
        _ingested("h2"),
        ParseOutcome(results=[_raw_result()], unparsed_rows=[]),
        datetime.date(2026, 5, 2),
        DateSource.PARSED,
        processing_status="needs_review",
    )
    res1 = repo.get_results_for_report(r1)[0]

    with open_connection(db_path) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 3
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []

        # Result from r1 cannot be attached to r2 in review_events.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO result_review_events (result_id, report_id, user_id, previous_parameter_id, new_parameter_id, previous_parse_status, new_parse_status, previous_review_reasons_json, new_review_reasons_json, reviewer_note, reviewed_at) "
                "VALUES (?, ?, 'u2', NULL, 'CBC_HEMOGLOBIN', 'NEEDS_REVIEW', 'VERIFIED', '[]', '[]', '', '2026-05-01T00:00:00Z');",
                (res1.id, r2),
            )

    # Confirm mapping creates event, and UPDATE on event is blocked (append-only).
    _, event, _ = repo.resolve_result_parameter(
        "u1", r1, res1.id, "CBC_HEMOGLOBIN", "Matched Hb"
    )
    with open_connection(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE result_review_events SET reviewer_note = 'tampered' WHERE id = ?;",
                (event.id,),
            )

    # Deleting report cascades to result_review_events.
    repo.delete_report(r1)
    assert repo.get_review_events("u1", report_id=r1) == []


def test_v2_to_v3_migration_idempotency_and_rollback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v2->v3 migration is idempotent and rolls back cleanly on simulated failure."""
    db_path = tmp_path / "v2_up.db"
    # Create v3 then downgrade user_version & drop result_review_events to simulate v2.
    ReportRepository(db_path)
    with open_connection(db_path) as conn:
        with conn:
            conn.execute("DROP TABLE result_review_events;")
            conn.execute("PRAGMA user_version = 2;")

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Simulated v2->v3 failure")

    monkeypatch.setattr("database.migrations.CREATE_RESULT_REVIEW_EVENTS_TABLE", "INVALID SQL;")
    with pytest.raises(sqlite3.OperationalError):
        _migrate_v2_to_v3(db_path)
    with sqlite3.connect(db_path) as c:
        assert c.execute("PRAGMA user_version;").fetchone()[0] == 2

    monkeypatch.undo()
    rep = ensure_schema_and_migrate(db_path)
    assert (rep.from_version, rep.to_version) == (2, 3)
    rep2 = ensure_schema_and_migrate(db_path)
    assert (rep2.from_version, rep2.to_version) == (3, 3)


def test_repository_resolution_immutability_and_error_guards(tmp_path: Path) -> None:
    """Repository enforces ownership, active registry, stale-state conflict, and raw immutability."""
    db_path = tmp_path / "repo_res.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    repo.create_user("u2", "u2@example.com", "U2", "hash")
    repo.deactivate_parameter("TSH")

    r1 = repo.save_report(
        "u1",
        _ingested("h_imm"),
        ParseOutcome(
            results=[
                _raw_result(
                    original_name="HB (custom)",
                    value=14.2,
                    value_text="14.2",
                    unit="g/dL",
                    lab_flag="",
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
        processing_status="needs_review",
    )
    before = repo.get_results_for_report(r1)[0]

    # Cross-user access rejected.
    with pytest.raises(ReportNotFoundError):
        repo.resolve_result_parameter("u2", r1, before.id, "CBC_HEMOGLOBIN")

    # Inactive & unknown parameter rejected.
    with pytest.raises(InvalidParameterError):
        repo.resolve_result_parameter("u1", r1, before.id, "TSH")
    with pytest.raises(InvalidParameterError):
        repo.resolve_result_parameter("u1", r1, before.id, "DOES_NOT_EXIST")

    # Valid confirmation.
    after, ev, proc_status = repo.resolve_result_parameter(
        "u1", r1, before.id, "CBC_HEMOGLOBIN", "Confirmed Hb"
    )
    assert after.parameter_id == "CBC_HEMOGLOBIN"
    assert after.parse_status == ParseStatus.VERIFIED
    assert proc_status == "processed"
    assert ev.new_parameter_id == "CBC_HEMOGLOBIN"

    # Immutable raw fields untouched.
    assert (
        after.original_name,
        after.value,
        after.value_text,
        after.unit,
        after.ref_original_text,
        after.ref_low,
        after.ref_high,
        after.status,
        after.lab_flag,
        after.source_page,
        after.source_position,
        after.source_raw_text,
    ) == (
        before.original_name,
        before.value,
        before.value_text,
        before.unit,
        before.ref_original_text,
        before.ref_low,
        before.ref_high,
        before.status,
        before.lab_flag,
        before.source_page,
        before.source_position,
        before.source_raw_text,
    )

    # Stale/second resolution rejected.
    with pytest.raises(ResultResolutionConflictError):
        repo.resolve_result_parameter("u1", r1, before.id, "CBC_HEMOGLOBIN")


@pytest.mark.parametrize(
    ("kwargs", "expected_status", "expected_reason"),
    [
        ({"unit": "", "reasons": [REASON_UNMAPPED_TEST_NAME, REASON_MISSING_UNIT]}, ParseStatus.NEEDS_REVIEW, REASON_MISSING_UNIT),
        ({"unit": "xyz/L", "reasons": [REASON_UNMAPPED_TEST_NAME, REASON_UNIT_NOT_RECOGNIZED]}, ParseStatus.NEEDS_REVIEW, REASON_UNIT_NOT_RECOGNIZED),
        ({"value": 999.0, "value_text": "999.0", "reasons": [REASON_UNMAPPED_TEST_NAME, REASON_IMPLAUSIBLE_VALUE]}, ParseStatus.NEEDS_REVIEW, REASON_IMPLAUSIBLE_VALUE),
        ({"ref_low": None, "ref_high": None, "ref_type": RangeType.MISSING, "ref_text": "", "status": ResultStatus.UNKNOWN, "reasons": [REASON_UNMAPPED_TEST_NAME, REASON_MISSING_RANGE]}, ParseStatus.NEEDS_REVIEW, REASON_MISSING_RANGE),
        ({"ref_low": None, "ref_high": None, "ref_type": RangeType.UNPARSEABLE, "ref_text": "bad", "status": ResultStatus.UNKNOWN, "reasons": [REASON_UNMAPPED_TEST_NAME, REASON_UNPARSEABLE_RANGE]}, ParseStatus.NEEDS_REVIEW, REASON_UNPARSEABLE_RANGE),
        ({"status": ResultStatus.NORMAL, "lab_flag": "H", "reasons": [REASON_UNMAPPED_TEST_NAME, REASON_LAB_FLAG_DISAGREES]}, ParseStatus.NEEDS_REVIEW, REASON_LAB_FLAG_DISAGREES),
        ({"reasons": [REASON_AMBIGUOUS_TEST_NAME]}, ParseStatus.VERIFIED, None),
    ],
)
def test_validation_preserves_non_mapping_reasons(
    tmp_path: Path,
    kwargs: dict,
    expected_status: ParseStatus,
    expected_reason: str | None,
) -> None:
    """Confirming parameter clears only mapping reasons; remaining validation issues keep NEEDS_REVIEW."""
    repo = ReportRepository(tmp_path / "val.db")
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    r1 = repo.save_report(
        "u1",
        _ingested("h_val"),
        ParseOutcome(results=[_raw_result(**kwargs)], unparsed_rows=[]),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
        processing_status="needs_review",
    )
    res = repo.get_results_for_report(r1)[0]
    updated, _, proc = repo.resolve_result_parameter("u1", r1, res.id, "CBC_HEMOGLOBIN")
    assert updated.parse_status == expected_status
    if expected_reason:
        assert expected_reason in updated.review_reasons
        assert proc == "needs_review"
    else:
        assert updated.review_reasons == []
        assert proc == "processed"


def test_offset_conversion_and_memory_rollback_on_failure(tmp_path: Path) -> None:
    """Non-zero offset conversion works; memory rebuild failure rolls back result & audit atomically."""
    repo = ReportRepository(tmp_path / "mem_rb.db")
    repo.create_user("u1", "u1@example.com", "U1", "hash")
    repo.upsert_parameter(
        ParameterRegistryEntry(
            parameter_id="TEMP_C",
            canonical_name="Body Temp",
            display_name="Body Temp",
            category="Vitals",
            canonical_unit="C",
            plausible_min=30.0,
            plausible_max=45.0,
        )
    )
    with open_connection(repo.db_path) as conn:
        with conn:
            conn.execute(
                "INSERT INTO unit_conversions (parameter_id, unit_raw, unit_normalized_key, scale_factor, offset_value) "
                "VALUES ('TEMP_C', 'F', 'f', 0.5555555556, -17.7777777778);"
            )

    r1 = repo.save_report(
        "u1",
        _ingested("h_t1"),
        ParseOutcome(
            results=[
                _raw_result(
                    original_name="Temp",
                    value=98.6,
                    value_text="98.6",
                    unit="F",
                    ref_low=97.0,
                    ref_high=99.5,
                    ref_text="97.0 - 99.5",
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
        processing_status="needs_review",
    )
    res = repo.get_results_for_report(r1)[0]

    def _boom_mem(conn: sqlite3.Connection, uid: str) -> None:
        raise RuntimeError("Simulated memory failure")

    with pytest.raises(RuntimeError, match="Simulated memory failure"):
        repo.resolve_result_parameter(
            "u1", r1, res.id, "TEMP_C", memory_rebuilder=_boom_mem
        )

    # Nothing committed: result is still unmapped, 0 review events.
    unchanged = repo.get_results_for_report(r1)[0]
    assert unchanged.parameter_id is None
    assert unchanged.parse_status == ParseStatus.NEEDS_REVIEW
    assert repo.get_review_events("u1", report_id=r1) == []

    # Succeeds normally -> enters longitudinal profile.
    updated, _, _ = repo.resolve_result_parameter("u1", r1, res.id, "TEMP_C")
    assert updated.value_canonical == pytest.approx(37.0, abs=1e-4)
    prof = repo.get_test_profile("u1", "TEMP_C")
    assert prof is not None and prof.times_seen == 1


def _make_pdf(rows: list[list[str]]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont("Helvetica", 11)
    c.drawString(50, 780, "City Lab")
    c.drawString(50, 760, "Report Date: 10/01/2026")
    t = Table(rows, colWidths=[140, 80, 80, 140])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.black)]))
    t.wrapOn(c, 440, 400)
    t.drawOn(c, 50, 560)
    c.save()
    return buf.getvalue()


def test_day3a_api_end_to_end_security_and_unparsed_status(tmp_path: Path) -> None:
    """Test Day 3A review queue, parameter search, resolution, 404/409/422, and unparsed-row status."""
    app = create_app(app_settings=AppSettings(database_path=str(tmp_path / "api3a.db")))
    with TestClient(app) as client:
        t1 = client.post(
            "/api/v1/auth/register",
            json={"email": "u1@example.com", "password": "Password123!", "full_name": "U1"},
        ).json()["data"]["access_token"]
        t2 = client.post(
            "/api/v1/auth/register",
            json={"email": "u2@example.com", "password": "Password123!", "full_name": "U2"},
        ).json()["data"]["access_token"]
        h1 = {"Authorization": f"Bearer {t1}"}
        h2 = {"Authorization": f"Bearer {t2}"}

        # Upload PDF with 1 unmapped test + 1 unparsed row.
        pdf = _make_pdf([
            ["Test", "Result", "Unit", "Reference Range"],
            ["Mystery Hb Marker", "14.2", "g/dL", "13.0 - 17.0"],
            ["", "123", "mg/dL", "10 - 20"],
        ])
        up = client.post("/api/v1/reports/upload", headers=h1, files={"file": ("rev.pdf", pdf, "application/pdf")})
        assert up.status_code == 201
        rid = up.json()["data"]["report"]["id"]
        assert up.json()["data"]["processing_status"] == "needs_review"

        # Queue & search endpoints.
        q1 = client.get("/api/v1/reports/review/queue", headers=h1).json()["data"]
        assert q1["mappable_count"] == 1
        result_id = q1["items"][0]["result_id"]

        search = client.get("/api/v1/reports/parameters/search?q=hemoglobin", headers=h1).json()["data"]
        assert any(p["parameter_id"] == "CBC_HEMOGLOBIN" for p in search)

        # Cross-user 404.
        assert (
            client.post(
                f"/api/v1/reports/{rid}/results/{result_id}/resolve",
                headers=h2,
                json={"parameter_id": "CBC_HEMOGLOBIN"},
            ).status_code
            == 404
        )
        # Invalid parameter 422.
        assert (
            client.post(
                f"/api/v1/reports/{rid}/results/{result_id}/resolve",
                headers=h1,
                json={"parameter_id": "NOPE"},
            ).status_code
            == 422
        )

        # Confirm mapping -> result becomes VERIFIED, but report remains needs_review due to unparsed row.
        res = client.post(
            f"/api/v1/reports/{rid}/results/{result_id}/resolve",
            headers=h1,
            json={"parameter_id": "CBC_HEMOGLOBIN", "reviewer_note": "Verified manually"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["result"]["parse_status"] == "VERIFIED"
        assert res.json()["data"]["processing_status"] == "needs_review"

        # Duplicate submission -> 409 Conflict.
        dup = client.post(
            f"/api/v1/reports/{rid}/results/{result_id}/resolve",
            headers=h1,
            json={"parameter_id": "CBC_HEMOGLOBIN"},
        )
        assert dup.status_code == 409

        # Review detail shows unparsed row & audit event.
        det = client.get(f"/api/v1/reports/{rid}/review", headers=h1).json()["data"]
        assert len(det["unparsed_rows"]) >= 1
        assert len(det["review_events"]) == 1
        assert det["review_events"][0]["reviewer_note"] == "Verified manually"
