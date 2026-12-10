"""Tests for database.repository."""

import datetime
import sqlite3
from pathlib import Path

import pytest

from database import repository as repo_module
from database.connection import open_connection
from database.models import DateSource
from database.repository import ReportRepository
from services.errors import DuplicateReportError, ReportNotFoundError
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
from services.schemas import IngestedReport, LabeledDate, ReportMetadata


def _make_ingested(file_hash: str, lab_name: str = "City Lab") -> IngestedReport:
    """Create a synthetic IngestedReport for repository tests."""
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["page 1"],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=LabeledDate(
                value=datetime.date(2026, 5, 1),
                label="collection date",
                is_ambiguous=False,
            ),
            lab_name=lab_name,
            page_count=1,
        ),
    )


def _make_result(
    test_id: str | None = "CBC_HEMOGLOBIN",
    value: float = 14.2,
    ref_text: str = "12 - 16",
    low: float | None = 12.0,
    high: float | None = 16.0,
    status: ResultStatus = ResultStatus.NORMAL,
    parse_status: ParseStatus = ParseStatus.VERIFIED,
    reasons: list[str] | None = None,
) -> ParsedResult:
    """Create a synthetic ParsedResult for repository tests."""
    return ParsedResult(
        original_name="Hemoglobin",
        test_id=test_id,
        canonical_name="Hemoglobin" if test_id else None,
        value=value,
        value_text=str(value),
        unit="g/dL",
        unit_normalized="g/dL" if test_id else None,
        value_canonical=value if test_id else None,
        reference=ParsedRange(
            low=low,
            high=high,
            low_inclusive=True,
            high_inclusive=True,
            range_type=RangeType.TWO_SIDED,
            original_text=ref_text,
        ),
        ref_low_canonical=low if test_id else None,
        ref_high_canonical=high if test_id else None,
        status=status,
        lab_flag="",
        is_lab_critical=False,
        parse_status=parse_status,
        review_reasons=reasons or [],
        source=SourceInfo(
            page_number=1,
            position=1,
            method=ExtractionMethod.TABLE,
            raw_text="Hb | 14.2",
        ),
    )


def test_save_report_round_trip(tmp_path: Path) -> None:
    """Every stored report and result field matches the input objects."""
    repo = ReportRepository(tmp_path / "test.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    parsed = _make_result(
        reasons=["lab_flag_disagrees"], parse_status=ParseStatus.NEEDS_REVIEW
    )
    report_id = repo.save_report(
        "u1",
        _make_ingested("h1"),
        ParseOutcome(results=[parsed], unparsed_rows=[]),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
    )
    stored_report = repo.get_report(report_id)
    assert stored_report.file_hash == "h1"
    assert stored_report.date_source == DateSource.PARSED
    assert stored_report.is_excluded is False

    stored_results = repo.get_results_for_report(report_id)
    assert len(stored_results) == 1
    row = stored_results[0]
    assert row.ref_original_text == "12 - 16"
    assert row.ref_low_inclusive is True and row.ref_high_inclusive is True
    assert row.value_canonical == 14.2
    assert row.review_reasons == ["lab_flag_disagrees"]
    assert row.source_raw_text == "Hb | 14.2"


def test_duplicates_rejected_per_user_and_allowed_across_users(tmp_path: Path) -> None:
    """Same (user, hash) raises DuplicateReportError; different user is allowed."""
    repo = ReportRepository(tmp_path / "test.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    outcome = ParseOutcome(results=[_make_result()], unparsed_rows=[])
    repo.save_report(
        "u1",
        _make_ingested("same_hash"),
        outcome,
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
    )

    with pytest.raises(DuplicateReportError, match="2026-05-01"):
        repo.save_report(
            "u1",
            _make_ingested("same_hash"),
            outcome,
            datetime.date(2026, 5, 1),
            DateSource.PARSED,
        )

    assert len(repo.list_reports("u1")) == 1
    other_id = repo.save_report(
        "u2",
        _make_ingested("same_hash"),
        outcome,
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
    )
    assert other_id > 0


def test_save_report_is_atomic_on_result_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure on the second result rolls back the report and first result."""
    db_path = tmp_path / "atomic.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    original_insert = repo_module._insert_result_row
    calls = 0

    def failing_insert(connection: sqlite3.Connection, params: tuple) -> None:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("boom on second result")
        original_insert(connection, params)

    monkeypatch.setattr(repo_module, "_insert_result_row", failing_insert)
    outcome = ParseOutcome(
        results=[_make_result(), _make_result(value=15.0)], unparsed_rows=[]
    )
    with pytest.raises(RuntimeError, match="boom"):
        repo.save_report(
            "u1",
            _make_ingested("h_fail"),
            outcome,
            datetime.date(2026, 5, 1),
            DateSource.PARSED,
        )

    conn = open_connection(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM reports;").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM results;").fetchone()[0] == 0
    finally:
        conn.close()


def test_results_immutability_trigger(tmp_path: Path) -> None:
    """Immutable columns raise IntegrityError on UPDATE; review columns succeed."""
    db_path = tmp_path / "imm.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    report_id = repo.save_report(
        "u1",
        _make_ingested("h_imm"),
        ParseOutcome(results=[_make_result()], unparsed_rows=[]),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
    )
    result_id = repo.get_results_for_report(report_id)[0].id

    conn = open_connection(db_path)
    try:
        for sql, val in [
            ("UPDATE results SET status = ? WHERE id = ?", "HIGH"),
            ("UPDATE results SET value = ? WHERE id = ?", 99.0),
            ("UPDATE results SET unit = ? WHERE id = ?", "mg/dL"),
            ("UPDATE results SET ref_original_text = ? WHERE id = ?", "10 - 20"),
            ("UPDATE results SET ref_low = ? WHERE id = ?", 10.0),
            ("UPDATE results SET ref_high_inclusive = ? WHERE id = ?", 0),
        ]:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(sql, (val, result_id))

        with conn:
            conn.execute(
                "UPDATE results SET parse_status = ? WHERE id = ?",
                ("NEEDS_REVIEW", result_id),
            )
            conn.execute(
                "UPDATE results SET parameter_id = ? WHERE id = ?",
                ("ALT_SGPT", result_id),
            )
    finally:
        conn.close()


def test_history_ordering_filters_and_preserved_ranges(tmp_path: Path) -> None:
    """History orders by report_date then id, preserves ranges, and filters excluded/unverified."""
    repo = ReportRepository(tmp_path / "hist.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r2 = repo.save_report(
        "u1",
        _make_ingested("h2"),
        ParseOutcome(
            results=[_make_result(value=13.5, ref_text="13 - 17", low=13.0, high=17.0)],
            unparsed_rows=[],
        ),
        datetime.date(2026, 6, 1),
        DateSource.USER_CONFIRMED,
    )
    r1 = repo.save_report(
        "u1",
        _make_ingested("h1"),
        ParseOutcome(
            results=[_make_result(value=12.5, ref_text="12 - 16", low=12.0, high=16.0)],
            unparsed_rows=[],
        ),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
    )
    r3 = repo.save_report(
        "u1",
        _make_ingested("h3"),
        ParseOutcome(
            results=[
                _make_result(
                    value=14.0,
                    parse_status=ParseStatus.NEEDS_REVIEW,
                    reasons=["missing_unit"],
                ),
                _make_result(test_id=None, value=9.0),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
    )

    assert [r.id for r in repo.list_reports("u1")] == [r1, r3, r2]
    history = repo.get_test_history("u1", "CBC_HEMOGLOBIN")
    assert [(h.report_id, h.ref_original_text) for h in history] == [
        (r1, "12 - 16"),
        (r2, "13 - 17"),
    ]

    with_unverified = repo.get_test_history("u1", "CBC_HEMOGLOBIN", verified_only=False)
    assert [h.report_id for h in with_unverified] == [r1, r3, r2]

    repo.set_report_excluded(r1, True)
    assert [h.report_id for h in repo.get_test_history("u1", "CBC_HEMOGLOBIN")] == [r2]
    assert [
        h.report_id
        for h in repo.get_test_history("u1", "CBC_HEMOGLOBIN", include_excluded=True)
    ] == [r1, r2]


def test_delete_report_cascades_and_delete_all_user_data(tmp_path: Path) -> None:
    """delete_report cascades cleanly; delete_all_user_data isolates by user."""
    db_path = tmp_path / "del.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    r1 = repo.save_report(
        "u1",
        _make_ingested("h1"),
        ParseOutcome(results=[_make_result()], unparsed_rows=[]),
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
    )
    r2 = repo.save_report(
        "u1",
        _make_ingested("h2"),
        ParseOutcome(results=[_make_result()], unparsed_rows=[]),
        datetime.date(2026, 6, 1),
        DateSource.PARSED,
    )
    u2_r = repo.save_report(
        "u2",
        _make_ingested("h3"),
        ParseOutcome(results=[_make_result()], unparsed_rows=[]),
        datetime.date(2026, 6, 1),
        DateSource.PARSED,
    )

    conn = open_connection(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO change_log (user_id, report_id, previous_report_id, parameter_id, label, current_status, created_at) "
                "VALUES ('u1', ?, NULL, 'CBC_HEMOGLOBIN', 'stable', 'NORMAL', '2026-05-01T00:00:00Z');",
                (r1,),
            )
            conn.execute(
                "INSERT INTO analysis_notes (report_id, summary_text, model_name, created_at) "
                "VALUES (?, 'note', 'm', '2026-05-01T00:00:00Z');",
                (r1,),
            )
            conn.execute(
                "INSERT INTO test_profiles (user_id, parameter_id, times_seen, times_abnormal, current_status, streak_length, watch_state, updated_at) "
                "VALUES ('u1', 'CBC_HEMOGLOBIN', 1, 0, 'NORMAL', 0, 'normal', '2026-05-01T00:00:00Z'), "
                "('u2', 'CBC_HEMOGLOBIN', 1, 0, 'NORMAL', 0, 'normal', '2026-05-01T00:00:00Z');",
            )
    finally:
        conn.close()

    repo.delete_report(r1)
    assert [r.id for r in repo.list_reports("u1")] == [r2]

    with pytest.raises(ReportNotFoundError):
        repo.delete_report(9999)
    with pytest.raises(ReportNotFoundError):
        repo.set_report_excluded(9999, True)

    repo.delete_all_user_data("u1")
    assert repo.list_reports("u1") == []
    assert [r.id for r in repo.list_reports("u2")] == [u2_r]


def test_history_same_day_report_id_and_source_position_ordering(
    tmp_path: Path,
) -> None:
    """Same-day reports order by report_id, and rows within a report by page then position."""
    repo = ReportRepository(tmp_path / "order.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    p2_pos2 = _make_result(value=15.0).model_copy(
        update={
            "source": SourceInfo(
                page_number=2, position=2, method=ExtractionMethod.TABLE, raw_text="p2"
            )
        }
    )
    p1_pos3 = _make_result(value=14.0).model_copy(
        update={
            "source": SourceInfo(
                page_number=1, position=3, method=ExtractionMethod.TABLE, raw_text="p1"
            )
        }
    )
    r1 = repo.save_report(
        "u1",
        _make_ingested("d1"),
        ParseOutcome(results=[p2_pos2, p1_pos3], unparsed_rows=[]),
        datetime.date(2026, 5, 1),
        DateSource.USER_CONFIRMED,
    )
    r2 = repo.save_report(
        "u1",
        _make_ingested("d2"),
        ParseOutcome(results=[_make_result(value=16.0)], unparsed_rows=[]),
        datetime.date(2026, 5, 1),
        DateSource.USER_CONFIRMED,
    )

    history = repo.get_user_test_history("u1", "CBC_HEMOGLOBIN")
    assert [(h.report_id, h.value) for h in history] == [
        (r1, 14.0),
        (r1, 15.0),
        (r2, 16.0),
    ]
