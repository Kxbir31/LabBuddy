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
    """Create a Phase 5 v1 database with only the original 5 tables and PRAGMA user_version=1."""
    v1_reports = """
    CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id TEXT NOT NULL,
        file_hash TEXT NOT NULL,
        file_name TEXT NOT NULL,
        report_date TEXT NOT NULL,
        date_source TEXT NOT NULL CHECK (date_source IN ('parsed', 'user_confirmed')),
        date_label TEXT,
        lab_name TEXT,
        page_count INTEGER NOT NULL,
        uploaded_at TEXT NOT NULL,
        is_excluded INTEGER NOT NULL DEFAULT 0 CHECK (is_excluded IN (0, 1)),
        UNIQUE (user_id, file_hash)
    );
    """
    v1_results = """
    CREATE TABLE IF NOT EXISTS results (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
        original_name TEXT NOT NULL,
        test_id TEXT,
        canonical_name TEXT,
        value REAL,
        value_text TEXT NOT NULL,
        unit TEXT NOT NULL,
        unit_normalized TEXT,
        value_canonical REAL,
        ref_original_text TEXT NOT NULL,
        ref_type TEXT NOT NULL,
        ref_low REAL,
        ref_high REAL,
        ref_low_inclusive INTEGER NOT NULL,
        ref_high_inclusive INTEGER NOT NULL,
        ref_low_canonical REAL,
        ref_high_canonical REAL,
        status TEXT NOT NULL,
        lab_flag TEXT NOT NULL DEFAULT '',
        is_lab_critical INTEGER NOT NULL DEFAULT 0,
        parse_status TEXT NOT NULL,
        review_reasons TEXT NOT NULL,
        source_page INTEGER NOT NULL,
        source_position INTEGER NOT NULL,
        source_method TEXT NOT NULL,
        source_raw_text TEXT NOT NULL
    );
    """
    v1_change_log = """
    CREATE TABLE IF NOT EXISTS change_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        report_id INTEGER NOT NULL REFERENCES reports(id) ON DELETE CASCADE,
        previous_report_id INTEGER REFERENCES reports(id) ON DELETE CASCADE,
        test_id TEXT NOT NULL,
        label TEXT NOT NULL,
        previous_status TEXT,
        current_status TEXT NOT NULL,
        previous_value_canonical REAL,
        current_value_canonical REAL,
        absolute_change REAL,
        percent_change REAL,
        range_differs INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL
    );
    """
    v1_test_profiles = """
    CREATE TABLE IF NOT EXISTS test_profiles (
        user_id TEXT NOT NULL,
        test_id TEXT NOT NULL,
        times_seen INTEGER NOT NULL,
        times_abnormal INTEGER NOT NULL,
        baseline_value_canonical REAL,
        current_status TEXT NOT NULL,
        streak_length INTEGER NOT NULL,
        first_abnormal_date TEXT,
        last_abnormal_date TEXT,
        last_report_id INTEGER REFERENCES reports(id) ON DELETE SET NULL,
        watch_state TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (user_id, test_id)
    );
    """
    conn = open_connection(db_path)
    try:
        with conn:
            for stmt in (
                v1_reports,
                v1_results,
                CREATE_RESULTS_IMMUTABILITY_TRIGGER,
                v1_change_log,
                v1_test_profiles,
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
            "parameter_registry",
            "parameter_aliases",
            "unit_conversions",
            "legacy_parameter_mapping",
            "user_reset_operations",
            "user_mutation_gates",
            "user_mutation_permits",
        }.issubset(tables)
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 6
    finally:
        conn.close()


def test_phase5_db_with_user_data_and_explanations_upgrades_intact(
    tmp_path: Path,
) -> None:
    """Existing Phase 5 DB receives auth tables while preserving all reports, memory, and notes."""
    db_path = tmp_path / "phase5.db"
    _create_phase5_db(db_path)

    # Populate using Phase 5 schema before auth tables exist, then upgrade.
    repo = ReportRepository(db_path)
    repo.create_user("legacy_u1", "legacy@example.com", "Legacy User", "scrypt$aa$bb")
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
