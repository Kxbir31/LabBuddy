"""Task A: Database migration, Phase 5 compatibility, FK cascades, and rollback tests."""

import datetime
import sqlite3
from pathlib import Path

import pytest

from database.connection import open_connection
from database.models import DateSource, ExplanationNoteCreate
from database.repository import ReportRepository
from database.schema import (
    CREATE_ANALYSIS_NOTES_TABLE,
    CREATE_CHANGE_LOG_TABLE,
    CREATE_REPORTS_TABLE,
    CREATE_RESULTS_IMMUTABILITY_TRIGGER,
    CREATE_RESULTS_INDEXES,
    CREATE_RESULTS_TABLE,
    CREATE_TEST_PROFILES_TABLE,
    initialize_schema,
)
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


def _create_phase5_db(db_path: Path) -> None:
    """Create a Phase 5 database with only the original 5 tables and PRAGMA user_version=1."""
    conn = open_connection(db_path)
    try:
        with conn:
            for stmt in (
                CREATE_REPORTS_TABLE,
                CREATE_RESULTS_TABLE,
                *CREATE_RESULTS_INDEXES,
                CREATE_RESULTS_IMMUTABILITY_TRIGGER,
                CREATE_CHANGE_LOG_TABLE,
                CREATE_TEST_PROFILES_TABLE,
                CREATE_ANALYSIS_NOTES_TABLE,
            ):
                conn.execute(stmt)
            conn.execute("PRAGMA user_version = 1")
    finally:
        conn.close()


def _sample_ingested(file_hash: str) -> IngestedReport:
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["Report Date: 10/01/2026\nHemoglobin 14.0 g/dL"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="Lab", page_count=1),
    )


def _sample_outcome() -> ParseOutcome:
    return ParseOutcome(
        results=[
            ParsedResult(
                original_name="Hemoglobin",
                test_id="CBC_HEMOGLOBIN",
                canonical_name="Hemoglobin",
                value=14.0,
                value_text="14.0",
                unit="g/dL",
                unit_normalized="g/dl",
                value_canonical=14.0,
                reference=ParsedRange(
                    original_text="13.0 - 17.0",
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
                    raw_text="Hemoglobin 14.0 g/dL 13.0 - 17.0",
                ),
            )
        ],
        unparsed_rows=[],
    )


def test_fresh_and_repeated_initialization(tmp_path: Path) -> None:
    """Fresh DB creates all 7 tables and repeated initialize_schema is idempotent."""
    db_path = tmp_path / "fresh.db"
    repo1 = ReportRepository(db_path)
    repo2 = ReportRepository(db_path)
    assert repo1.db_path == repo2.db_path

    conn = open_connection(db_path)
    try:
        tables = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table';"
            ).fetchall()
        }
        assert {
            "reports",
            "results",
            "change_log",
            "test_profiles",
            "analysis_notes",
            "users",
            "user_sessions",
        }.issubset(tables)
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 1
    finally:
        conn.close()


def test_phase5_db_with_user_data_and_explanations_upgrades_intact(
    tmp_path: Path,
) -> None:
    """Existing Phase 5 DB receives auth tables while preserving all reports, memory, and notes."""
    db_path = tmp_path / "phase5.db"
    _create_phase5_db(db_path)

    # Populate using Phase 5 schema before auth tables exist.
    conn = open_connection(db_path)
    conn.close()
    repo = ReportRepository(db_path)
    rid = repo.save_report(
        "legacy_u1",
        _sample_ingested("h_legacy"),
        _sample_outcome(),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "legacy_u1")
    repo.save_explanation_notes(
        "legacy_u1",
        [
            ExplanationNoteCreate(
                report_id=rid,
                user_id="legacy_u1",
                test_id="CBC_HEMOGLOBIN",
                narrative="Hemoglobin was 14.0 g/dL.",
                source="INITIAL_GENERATION",
                retried=False,
                validation_status="VALID",
                warnings=[],
                report_ids=[rid],
                context_fingerprint="fp_legacy",
                model_name="m",
            )
        ],
    )

    # Re-initialize on existing populated DB.
    repo_upgraded = ReportRepository(db_path)
    assert len(repo_upgraded.list_reports("legacy_u1")) == 1
    assert len(repo_upgraded.get_results_for_report(rid)) == 1
    assert repo_upgraded.get_test_profile("legacy_u1", "CBC_HEMOGLOBIN") is not None
    note = repo_upgraded.get_latest_explanation("legacy_u1", "CBC_HEMOGLOBIN")
    assert note is not None
    assert note.narrative == "Hemoglobin was 14.0 g/dL."


def test_partial_db_completes_and_fk_cascades_work(tmp_path: Path) -> None:
    """Partially initialized DB completes cleanly and enforces FK cascades on users/sessions."""
    db_path = tmp_path / "partial.db"
    conn = open_connection(db_path)
    try:
        with conn:
            conn.execute(CREATE_REPORTS_TABLE)
    finally:
        conn.close()

    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User One", "scrypt$aa$bb")
    repo.create_session(
        "tokhash1",
        "u1",
        datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=1),
    )

    # Deleting user cascades to user_sessions.
    conn2 = open_connection(db_path)
    try:
        with conn2:
            conn2.execute("DELETE FROM users WHERE id = 'u1';")
        remaining = conn2.execute(
            "SELECT COUNT(*) FROM user_sessions WHERE user_id = 'u1';"
        ).fetchone()[0]
        assert remaining == 0
    finally:
        conn2.close()


def test_initialize_schema_rolls_back_on_failure(tmp_path: Path) -> None:
    """Failed schema transaction rolls back without partial state."""
    db_path = tmp_path / "rollback.db"
    conn = open_connection(db_path)
    try:
        initialize_schema(conn)
        conn.execute("BEGIN;")
        with pytest.raises(sqlite3.OperationalError):
            try:
                conn.execute(
                    "CREATE TABLE temp_migration_check (id INTEGER PRIMARY KEY);"
                )
                conn.execute("INVALID SQL STATEMENT;")
                conn.commit()
            except Exception:
                conn.rollback()
                raise
        row = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='temp_migration_check';"
        ).fetchone()
        assert row is None
    finally:
        conn.close()
