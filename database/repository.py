"""SQLite repository for saving and querying episodic reports and results."""

import datetime
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from database.connection import open_connection
from database.migrations import ensure_schema_and_migrate
from database.models import (
    DateSource,
    ExplanationNoteCreate,
    HistoryPoint,
    LegacyParameterMappingEntry,
    ParameterAliasEntry,
    ParameterRegistryEntry,
    ReportExplanationCreate,
    ResultReviewEvent,
    ReviewQueueItem,
    StoredExplanationNote,
    StoredReport,
    StoredReportExplanation,
    StoredResult,
    StoredSession,
    StoredUser,
    TestProfile,
    TransitionRecord,
    UnitConversionEntry,
)
from memory.profile_builder import _filter_usable_history, build_test_profile
from memory.transition_engine import build_transition
from services.errors import (
    DuplicateReportError,
    InvalidParameterError,
    ReportNotFoundError,
    ResultNotFoundError,
    ResultResolutionConflictError,
)
from services.result_schemas import (
    REASON_AMBIGUOUS_TEST_NAME,
    REASON_UNMAPPED_TEST_NAME,
    ExtractionMethod,
    ParsedRange,
    ParsedResult,
    ParseOutcome,
    ParseStatus,
    RangeType,
    ResultStatus,
)
from services.result_validator import revalidate_with_confirmed_parameter
from services.schemas import IngestedReport
from services.test_catalog import (
    CatalogEntry,
    UnitAlias,
    find_catalog_matches,
    normalize_test_name,
    normalize_unit_key,
)

INSERT_REPORT_SQL = """
INSERT INTO reports (
    user_id, file_hash, file_name, report_date, date_source,
    date_label, lab_name, page_count, uploaded_at,
    processing_status, extraction_metadata_json, is_excluded
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0);
"""

INSERT_RESULT_SQL = """
INSERT INTO results (
    report_id, original_name, parameter_id, canonical_name, value, value_text,
    unit, unit_normalized, value_canonical, ref_original_text, ref_type,
    ref_low, ref_high, ref_low_inclusive, ref_high_inclusive,
    ref_low_canonical, ref_high_canonical, status, lab_flag, is_lab_critical,
    parse_status, review_reasons, extraction_confidence,
    source_page, source_position, source_method, source_raw_text
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SELECT_HISTORY_SQL = """
SELECT
    rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
    rp.file_name, rp.date_source,
    rs.id AS result_id, rs.parameter_id, rs.original_name, rs.value, rs.value_canonical,
    rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
    rs.ref_low_canonical, rs.ref_high_canonical,
    rs.ref_low_inclusive, rs.ref_high_inclusive,
    rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical
FROM results rs
JOIN reports rp ON rp.id = rs.report_id
WHERE rp.user_id = ? AND rs.parameter_id = ?
  AND (? = 1 OR rp.is_excluded = 0)
  AND (? = 0 OR rs.parse_status = 'VERIFIED')
ORDER BY rp.report_date ASC, rp.id ASC, rs.source_page ASC, rs.source_position ASC;
"""

SELECT_ALL_USER_HISTORIES_SQL = """
SELECT
    rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
    rp.file_name, rp.date_source,
    rs.id AS result_id, rs.parameter_id, rs.original_name, rs.value, rs.value_canonical,
    rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
    rs.ref_low_canonical, rs.ref_high_canonical,
    rs.ref_low_inclusive, rs.ref_high_inclusive,
    rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical
FROM results rs
JOIN reports rp ON rp.id = rs.report_id
WHERE rp.user_id = ?
  AND rp.is_excluded = 0
  AND rs.parameter_id IS NOT NULL
  AND rs.parse_status = 'VERIFIED'
ORDER BY rs.parameter_id ASC, rp.report_date ASC, rp.id ASC, rs.source_page ASC, rs.source_position ASC;
"""

INSERT_PROFILE_SQL = """
INSERT INTO test_profiles (
    user_id, parameter_id, times_seen, times_abnormal, baseline_value_canonical,
    current_status, streak_length, first_abnormal_date, last_abnormal_date,
    last_report_id, watch_state, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

INSERT_TRANSITION_SQL = """
INSERT INTO change_log (
    user_id, report_id, previous_report_id, parameter_id, label, previous_status,
    current_status, previous_value_canonical, current_value_canonical,
    absolute_change, percent_change, range_differs, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

INSERT_ANALYSIS_NOTE_SQL = """
INSERT INTO analysis_notes (report_id, summary_text, model_name, created_at)
VALUES (?, ?, ?, ?);
"""

logger = logging.getLogger(__name__)


def _row_to_report(row: sqlite3.Row) -> StoredReport:
    """Map a SQLite row from reports to StoredReport."""
    row_keys = set(row.keys())
    raw_meta = row["extraction_metadata_json"] if "extraction_metadata_json" in row_keys else "{}"
    return StoredReport(
        id=row["id"],
        user_id=row["user_id"],
        file_hash=row["file_hash"],
        file_name=row["file_name"],
        report_date=datetime.date.fromisoformat(row["report_date"]),
        date_source=DateSource(row["date_source"]),
        date_label=row["date_label"],
        lab_name=row["lab_name"],
        page_count=row["page_count"],
        uploaded_at=datetime.datetime.fromisoformat(row["uploaded_at"]),
        processing_status=row["processing_status"] if "processing_status" in row_keys else "processed",
        extraction_metadata=json.loads(raw_meta or "{}"),
        is_excluded=bool(row["is_excluded"]),
    )


def _row_to_result(row: sqlite3.Row) -> StoredResult:
    """Map a SQLite row from results to StoredResult."""
    row_keys = set(row.keys())
    return StoredResult(
        id=row["id"],
        report_id=row["report_id"],
        original_name=row["original_name"],
        parameter_id=row["parameter_id"],
        canonical_name=row["canonical_name"],
        value=row["value"],
        value_text=row["value_text"],
        unit=row["unit"],
        unit_normalized=row["unit_normalized"],
        value_canonical=row["value_canonical"],
        ref_original_text=row["ref_original_text"],
        ref_type=RangeType(row["ref_type"]),
        ref_low=row["ref_low"],
        ref_high=row["ref_high"],
        ref_low_inclusive=bool(row["ref_low_inclusive"]),
        ref_high_inclusive=bool(row["ref_high_inclusive"]),
        ref_low_canonical=row["ref_low_canonical"],
        ref_high_canonical=row["ref_high_canonical"],
        status=ResultStatus(row["status"]),
        lab_flag=row["lab_flag"],
        is_lab_critical=bool(row["is_lab_critical"]),
        parse_status=ParseStatus(row["parse_status"]),
        review_reasons=json.loads(row["review_reasons"]),
        extraction_confidence=row["extraction_confidence"] if "extraction_confidence" in row_keys else None,
        source_page=row["source_page"],
        source_position=row["source_position"],
        source_method=ExtractionMethod(row["source_method"]),
        source_raw_text=row["source_raw_text"],
    )


def _row_to_history_point(row: sqlite3.Row) -> HistoryPoint:
    """Map a joined report+result row to HistoryPoint."""
    row_keys = set(row.keys())
    return HistoryPoint(
        report_id=row["report_id"],
        report_date=datetime.date.fromisoformat(row["report_date"]),
        lab_name=row["lab_name"],
        result_id=row["result_id"],
        parameter_id=row["parameter_id"],
        original_name=row["original_name"],
        canonical_name=row["canonical_name"] if "canonical_name" in row_keys else None,
        value=row["value"],
        value_text=row["value_text"] if "value_text" in row_keys else "",
        value_canonical=row["value_canonical"],
        unit=row["unit"],
        unit_normalized=row["unit_normalized"],
        canonical_unit=row["canonical_unit"] if "canonical_unit" in row_keys else None,
        ref_original_text=row["ref_original_text"],
        ref_type=RangeType(row["ref_type"]),
        ref_low_canonical=row["ref_low_canonical"],
        ref_high_canonical=row["ref_high_canonical"],
        ref_low_inclusive=bool(row["ref_low_inclusive"]),
        ref_high_inclusive=bool(row["ref_high_inclusive"]),
        status=ResultStatus(row["status"]),
        parse_status=ParseStatus(row["parse_status"]),
        lab_flag=row["lab_flag"],
        is_lab_critical=bool(row["is_lab_critical"]),
        is_excluded=bool(row["is_excluded"]),
        file_name=row["file_name"] if "file_name" in row_keys else None,
        date_source=DateSource(row["date_source"])
        if "date_source" in row_keys and row["date_source"]
        else None,
        source_page=row["source_page"] if "source_page" in row_keys else None,
        source_position=row["source_position"] if "source_position" in row_keys else None,
        source_method=ExtractionMethod(row["source_method"])
        if "source_method" in row_keys and row["source_method"]
        else None,
        source_raw_text=row["source_raw_text"] if "source_raw_text" in row_keys else None,
    )


def _row_to_profile(row: sqlite3.Row) -> TestProfile:
    """Map a SQLite row from test_profiles to TestProfile."""
    first_abn = row["first_abnormal_date"]
    last_abn = row["last_abnormal_date"]
    return TestProfile(
        user_id=row["user_id"],
        parameter_id=row["parameter_id"],
        times_seen=row["times_seen"],
        times_abnormal=row["times_abnormal"],
        baseline_value_canonical=row["baseline_value_canonical"],
        current_status=ResultStatus(row["current_status"]),
        streak_length=row["streak_length"],
        first_abnormal_date=datetime.date.fromisoformat(first_abn)
        if first_abn
        else None,
        last_abnormal_date=datetime.date.fromisoformat(last_abn) if last_abn else None,
        last_report_id=row["last_report_id"],
        watch_state=row["watch_state"],
        updated_at=datetime.datetime.fromisoformat(row["updated_at"]),
    )


def _row_to_transition(row: sqlite3.Row) -> TransitionRecord:
    """Map a SQLite row from change_log to TransitionRecord."""
    return TransitionRecord(
        user_id=row["user_id"] if "user_id" in row.keys() else None,
        report_id=row["report_id"],
        previous_report_id=row["previous_report_id"],
        parameter_id=row["parameter_id"],
        label=row["label"],
        previous_status=ResultStatus(row["previous_status"]),
        current_status=ResultStatus(row["current_status"]),
        previous_value_canonical=row["previous_value_canonical"],
        current_value_canonical=row["current_value_canonical"],
        absolute_change=row["absolute_change"],
        percent_change=row["percent_change"],
        range_differs=bool(row["range_differs"]),
        created_at=datetime.datetime.fromisoformat(row["created_at"]),
    )


def _result_to_row(report_id: int, result: ParsedResult) -> tuple[Any, ...]:
    """Convert a ParsedResult into a parameter tuple for INSERT_RESULT_SQL."""
    return (
        report_id,
        result.original_name,
        result.test_id,
        result.canonical_name,
        result.value,
        result.value_text,
        result.unit,
        result.unit_normalized,
        result.value_canonical,
        result.reference.original_text,
        result.reference.range_type.value,
        result.reference.low,
        result.reference.high,
        int(result.reference.low_inclusive),
        int(result.reference.high_inclusive),
        result.ref_low_canonical,
        result.ref_high_canonical,
        result.status.value,
        result.lab_flag,
        int(result.is_lab_critical),
        result.parse_status.value,
        json.dumps(result.review_reasons),
        None,
        result.source.page_number,
        result.source.position,
        result.source.method.value,
        result.source.raw_text,
    )


def _insert_result_row(
    connection: sqlite3.Connection, row_params: tuple[Any, ...]
) -> None:
    """Execute INSERT_RESULT_SQL for a single result row."""
    connection.execute(INSERT_RESULT_SQL, row_params)


def _insert_profile_row(connection: sqlite3.Connection, profile: TestProfile) -> None:
    """Execute INSERT_PROFILE_SQL for a single TestProfile."""
    connection.execute(
        INSERT_PROFILE_SQL,
        (
            profile.user_id,
            profile.parameter_id,
            profile.times_seen,
            profile.times_abnormal,
            profile.baseline_value_canonical,
            profile.current_status.value,
            profile.streak_length,
            profile.first_abnormal_date.isoformat()
            if profile.first_abnormal_date
            else None,
            profile.last_abnormal_date.isoformat()
            if profile.last_abnormal_date
            else None,
            profile.last_report_id,
            profile.watch_state,
            profile.updated_at.isoformat(),
        ),
    )


def _insert_transition_row(
    connection: sqlite3.Connection, transition: TransitionRecord
) -> None:
    """Execute INSERT_TRANSITION_SQL for a single TransitionRecord."""
    connection.execute(
        INSERT_TRANSITION_SQL,
        (
            transition.user_id,
            transition.report_id,
            transition.previous_report_id,
            transition.parameter_id,
            transition.label,
            transition.previous_status.value,
            transition.current_status.value,
            transition.previous_value_canonical,
            transition.current_value_canonical,
            transition.absolute_change,
            transition.percent_change,
            int(transition.range_differs),
            transition.created_at.isoformat(),
        ),
    )


def _try_row_to_explanation_note(row: sqlite3.Row) -> StoredExplanationNote | None:
    """Safely map an analysis_notes row to StoredExplanationNote, or None if corrupt."""
    try:
        payload = json.loads(row["summary_text"])
        if not isinstance(payload, dict):
            raise ValueError("summary_text JSON must be an object.")
        for required_key in (
            "user_id",
            "test_id",
            "narrative",
            "source",
            "context_fingerprint",
        ):
            val = payload.get(required_key)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"Missing or invalid required key '{required_key}'.")
        return StoredExplanationNote(
            id=row["id"],
            report_id=row["report_id"],
            user_id=payload["user_id"],
            test_id=payload["test_id"],
            narrative=payload["narrative"],
            source=payload["source"],
            retried=bool(payload["retried"]),
            validation_status=str(payload["validation_status"]),
            warnings=list(payload.get("warnings", [])),
            report_ids=list(payload["report_ids"]),
            context_fingerprint=payload["context_fingerprint"],
            error_category=payload.get("error_category"),
            model_name=row["model_name"],
            schema_version=str(payload.get("schema_version", "1.0")),
            created_at=datetime.datetime.fromisoformat(row["created_at"]),
        )
    except (
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
        ValidationError,
    ) as exc:
        logger.warning(
            "Skipping corrupted analysis_notes row id=%s: %s",
            row["id"],
            type(exc).__name__,
        )
        return None


def _insert_analysis_note_row(
    connection: sqlite3.Connection,
    report_id: int,
    summary_json: str,
    model_name: str | None,
    created_at: str,
) -> int:
    """Execute INSERT_ANALYSIS_NOTE_SQL and return the new row id."""
    cursor = connection.execute(
        INSERT_ANALYSIS_NOTE_SQL,
        (report_id, summary_json, model_name, created_at),
    )
    return int(cursor.lastrowid)


class ReportRepository:
    """Repository for persisting and querying episodic blood reports."""

    def __init__(self, db_path: Path) -> None:
        """Store the database path and ensure the v2 schema and seed are ready."""
        self.db_path = db_path
        ensure_schema_and_migrate(self.db_path)

    def find_report_by_hash(self, user_id: str, file_hash: str) -> StoredReport | None:
        """Return an existing report for (user_id, file_hash), or None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM reports WHERE user_id = ? AND file_hash = ?;",
                (user_id, file_hash),
            ).fetchone()
            return _row_to_report(row) if row is not None else None
        finally:
            connection.close()

    def save_report(
        self,
        user_id: str,
        ingested: IngestedReport,
        outcome: ParseOutcome,
        report_date: datetime.date,
        date_source: DateSource,
        processing_status: str = "processed",
        extraction_metadata: dict[str, Any] | None = None,
    ) -> int:
        """Atomically save a report and all its parsed results; return report id."""
        existing = self.find_report_by_hash(user_id, ingested.file_hash)
        if existing is not None:
            raise DuplicateReportError(existing.id, existing.report_date.isoformat())

        date_label = (
            ingested.metadata.report_date.label
            if ingested.metadata.report_date is not None
            else None
        )
        uploaded_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        metadata_json = json.dumps(extraction_metadata or {})
        connection = open_connection(self.db_path)
        try:
            # `with connection:` commits on success and rolls back the whole write on error.
            with connection:
                cursor = connection.execute(
                    INSERT_REPORT_SQL,
                    (
                        user_id,
                        ingested.file_hash,
                        ingested.file_name,
                        report_date.isoformat(),
                        date_source.value,
                        date_label,
                        ingested.metadata.lab_name,
                        ingested.metadata.page_count,
                        uploaded_at,
                        processing_status,
                        metadata_json,
                    ),
                )
                report_id = int(cursor.lastrowid)
                for result in outcome.results:
                    _insert_result_row(connection, _result_to_row(report_id, result))
            return report_id
        finally:
            connection.close()

    def get_report(self, report_id: int) -> StoredReport:
        """Fetch one report by id or raise ReportNotFoundError."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM reports WHERE id = ?;", (report_id,)
            ).fetchone()
            if row is None:
                raise ReportNotFoundError(f"Report #{report_id} not found.")
            return _row_to_report(row)
        finally:
            connection.close()

    def list_reports(self, user_id: str) -> list[StoredReport]:
        """List all reports for a user ordered by report_date then id."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT * FROM reports WHERE user_id = ? ORDER BY report_date ASC, id ASC;",
                (user_id,),
            ).fetchall()
            return [_row_to_report(row) for row in rows]
        finally:
            connection.close()

    def list_reports_paginated_with_counts(
        self,
        user_id: str,
        *,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[tuple[StoredReport, dict[str, int]]], int]:
        """Return one page of user-owned reports (newest first) with aggregated observation counts."""
        offset = max(0, (page - 1) * page_size)
        connection = open_connection(self.db_path)
        try:
            total = int(
                connection.execute(
                    "SELECT COUNT(*) FROM reports WHERE user_id = ?;",
                    (user_id,),
                ).fetchone()[0]
            )
            if total == 0:
                return [], 0
            report_rows = connection.execute(
                "SELECT * FROM reports WHERE user_id = ? "
                "ORDER BY report_date DESC, id DESC LIMIT ? OFFSET ?;",
                (user_id, page_size, offset),
            ).fetchall()
            reports = [_row_to_report(row) for row in report_rows]
            counts_by_report: dict[int, dict[str, int]] = {}
            if reports:
                placeholders = ",".join("?" for _ in reports)
                agg_rows = connection.execute(
                    f"SELECT report_id, "
                    f"COUNT(*) AS result_count, "
                    f"COALESCE(SUM(CASE WHEN parse_status = 'VERIFIED' THEN 1 ELSE 0 END), 0) AS verified_count, "
                    f"COALESCE(SUM(CASE WHEN parse_status = 'NEEDS_REVIEW' THEN 1 ELSE 0 END), 0) AS needs_review_count, "
                    f"COALESCE(SUM(CASE WHEN status IN ('LOW', 'HIGH') THEN 1 ELSE 0 END), 0) AS abnormal_count, "
                    f"COALESCE(SUM(CASE WHEN status = 'UNKNOWN' THEN 1 ELSE 0 END), 0) AS unknown_count "
                    f"FROM results WHERE report_id IN ({placeholders}) GROUP BY report_id;",
                    tuple(rep.id for rep in reports),
                ).fetchall()
                for row in agg_rows:
                    counts_by_report[int(row["report_id"])] = {
                        "result_count": int(row["result_count"]),
                        "verified_count": int(row["verified_count"]),
                        "needs_review_count": int(row["needs_review_count"]),
                        "abnormal_count": int(row["abnormal_count"]),
                        "unknown_count": int(row["unknown_count"]),
                    }
            empty_counts = {
                "result_count": 0,
                "verified_count": 0,
                "needs_review_count": 0,
                "abnormal_count": 0,
                "unknown_count": 0,
            }
            return [
                (rep, counts_by_report.get(rep.id, dict(empty_counts)))
                for rep in reports
            ], total
        finally:
            connection.close()

    def get_user_verified_history_counts(
        self, user_id: str, parameter_ids: list[str]
    ) -> dict[str, int]:
        """Batch count verified, non-excluded observations per parameter_id for a user."""
        unique_ids = [pid for pid in dict.fromkeys(parameter_ids) if pid]
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                f"SELECT rs.parameter_id, COUNT(*) AS cnt "
                f"FROM results rs "
                f"JOIN reports rp ON rp.id = rs.report_id "
                f"WHERE rp.user_id = ? AND rp.is_excluded = 0 "
                f"AND rs.parse_status = 'VERIFIED' "
                f"AND rs.parameter_id IN ({placeholders}) "
                f"GROUP BY rs.parameter_id;",
                (user_id, *unique_ids),
            ).fetchall()
            counts = {pid: 0 for pid in unique_ids}
            for row in rows:
                counts[str(row["parameter_id"])] = int(row["cnt"])
            return counts
        finally:
            connection.close()

    def get_user_test_profiles_by_ids(
        self, user_id: str, parameter_ids: list[str]
    ) -> dict[str, TestProfile]:
        """Batch load test_profiles keyed by parameter_id for a user."""
        unique_ids = [pid for pid in dict.fromkeys(parameter_ids) if pid]
        if not unique_ids:
            return {}
        placeholders = ",".join("?" for _ in unique_ids)
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                f"SELECT * FROM test_profiles "
                f"WHERE user_id = ? AND parameter_id IN ({placeholders});",
                (user_id, *unique_ids),
            ).fetchall()
            return {
                str(row["parameter_id"]): _row_to_profile(row)
                for row in rows
            }
        finally:
            connection.close()

    def get_results_for_report(self, report_id: int) -> list[StoredResult]:
        """Return all stored results for a report ordered by page and position."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT * FROM results WHERE report_id = ? "
                "ORDER BY source_page ASC, source_position ASC;",
                (report_id,),
            ).fetchall()
            return [_row_to_result(row) for row in rows]
        finally:
            connection.close()

    def get_verified_results_for_report(
        self,
        user_id: str,
        report_id: int,
        include_excluded: bool = False,
    ) -> list[StoredResult]:
        """Return all VERIFIED results for an owned report regardless of profile/history."""
        report = self.get_report(report_id)
        if report.user_id != user_id:
            raise ReportNotFoundError(f"Report #{report_id} not found.")
        if report.is_excluded and not include_excluded:
            return []

        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT rs.* FROM results rs "
                "JOIN reports rp ON rp.id = rs.report_id "
                "WHERE rp.user_id = ? AND rs.report_id = ? "
                "AND rs.parse_status = 'VERIFIED' "
                "ORDER BY rs.source_page ASC, rs.source_position ASC;",
                (user_id, report_id),
            ).fetchall()
            return [_row_to_result(row) for row in rows]
        finally:
            connection.close()

    def get_test_history(
        self,
        user_id: str,
        test_id: str,
        include_excluded: bool = False,
        verified_only: bool = True,
    ) -> list[HistoryPoint]:
        """Return chronological observations for one test_id for a user."""
        # By default, hide excluded reports and unverified rows so downstream
        # longitudinal trends only consider trusted measurements.
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                SELECT_HISTORY_SQL,
                (user_id, test_id, int(include_excluded), int(verified_only)),
            ).fetchall()
            return [_row_to_history_point(row) for row in rows]
        finally:
            connection.close()

    def set_report_excluded(self, report_id: int, excluded: bool) -> None:
        """Mark a report as excluded or included, raising if not found."""
        connection = open_connection(self.db_path)
        try:
            with connection:
                cursor = connection.execute(
                    "UPDATE reports SET is_excluded = ? WHERE id = ?;",
                    (int(excluded), report_id),
                )
                if cursor.rowcount == 0:
                    raise ReportNotFoundError(f"Report #{report_id} not found.")
        finally:
            connection.close()

    def delete_report(self, report_id: int) -> None:
        """Delete a report (cascading to results, change_log, and analysis_notes)."""
        connection = open_connection(self.db_path)
        try:
            with connection:
                cursor = connection.execute(
                    "DELETE FROM reports WHERE id = ?;", (report_id,)
                )
                if cursor.rowcount == 0:
                    raise ReportNotFoundError(f"Report #{report_id} not found.")
        finally:
            connection.close()

    def delete_all_user_data(
        self, user_id: str, *, keep_token_hash: str | None = None
    ) -> None:
        """Atomically delete all user reports, results, derived memory, and explanations."""
        connection = open_connection(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE;")
            try:
                connection.execute(
                    "DELETE FROM report_explanations WHERE user_id = ?;", (user_id,)
                )
                connection.execute("DELETE FROM reports WHERE user_id = ?;", (user_id,))
                connection.execute(
                    "DELETE FROM test_profiles WHERE user_id = ?;", (user_id,)
                )
                if keep_token_hash is not None:
                    revoked_at = datetime.datetime.now(
                        datetime.timezone.utc
                    ).isoformat()
                    connection.execute(
                        "UPDATE user_sessions SET revoked_at = ? "
                        "WHERE user_id = ? AND token_hash != ? AND revoked_at IS NULL;",
                        (revoked_at, user_id, keep_token_hash),
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        finally:
            connection.close()

    # --- Day 3B: Deterministic Longitudinal Query Helpers ---

    def query_parameter_history(
        self,
        user_id: str,
        parameter_id: str,
        *,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        include_excluded: bool = False,
        verified_only: bool = True,
        limit: int | None = None,
    ) -> list[HistoryPoint]:
        """Return chronological observations for (user_id, parameter_id) with date/limit filters.

        Includes inactive historical parameters (does not filter parameter_registry.is_active).
        When `limit` is provided, returns the latest `limit` observations in chronological order.
        """
        clauses = ["rp.user_id = ?", "rs.parameter_id = ?"]
        params: list[Any] = [user_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
        if verified_only:
            clauses.append("rs.parse_status = 'VERIFIED'")
        if start_date is not None:
            clauses.append("rp.report_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("rp.report_date <= ?")
            params.append(end_date.isoformat())

        where_sql = " AND ".join(clauses)
        base_select = f"""
            SELECT
                rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
                rp.file_name, rp.date_source,
                rs.id AS result_id, rs.parameter_id, rs.original_name,
                COALESCE(pr.canonical_name, rs.canonical_name) AS canonical_name,
                pr.canonical_unit,
                rs.value, rs.value_text, rs.value_canonical,
                rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
                rs.ref_low_canonical, rs.ref_high_canonical,
                rs.ref_low_inclusive, rs.ref_high_inclusive,
                rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical,
                rs.source_page, rs.source_position, rs.source_method, rs.source_raw_text
            FROM results rs
            JOIN reports rp ON rp.id = rs.report_id
            LEFT JOIN parameter_registry pr ON pr.parameter_id = rs.parameter_id
            WHERE {where_sql}
        """

        connection = open_connection(self.db_path)
        try:
            if limit is not None:
                rows = connection.execute(
                    base_select
                    + " ORDER BY rp.report_date DESC, rp.id DESC, rs.source_page DESC, rs.source_position DESC LIMIT ?;",
                    (*params, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = connection.execute(
                    base_select
                    + " ORDER BY rp.report_date ASC, rp.id ASC, rs.source_page ASC, rs.source_position ASC;",
                    tuple(params),
                ).fetchall()
            return [_row_to_history_point(row) for row in rows]
        finally:
            connection.close()

    def get_report_observation_for_parameter(
        self,
        user_id: str,
        report_id: int,
        parameter_id: str,
        *,
        include_excluded: bool = False,
        verified_only: bool = True,
    ) -> list[HistoryPoint]:
        """Return observations for (user_id, report_id, parameter_id) in deterministic order."""
        clauses = ["rp.user_id = ?", "rp.id = ?", "rs.parameter_id = ?"]
        params: list[Any] = [user_id, report_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
        if verified_only:
            clauses.append("rs.parse_status = 'VERIFIED'")
        where_sql = " AND ".join(clauses)

        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                f"""
                SELECT
                    rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
                    rp.file_name, rp.date_source,
                    rs.id AS result_id, rs.parameter_id, rs.original_name,
                    COALESCE(pr.canonical_name, rs.canonical_name) AS canonical_name,
                    pr.canonical_unit,
                    rs.value, rs.value_text, rs.value_canonical,
                    rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
                    rs.ref_low_canonical, rs.ref_high_canonical,
                    rs.ref_low_inclusive, rs.ref_high_inclusive,
                    rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical,
                    rs.source_page, rs.source_position, rs.source_method, rs.source_raw_text
                FROM results rs
                JOIN reports rp ON rp.id = rs.report_id
                LEFT JOIN parameter_registry pr ON pr.parameter_id = rs.parameter_id
                WHERE {where_sql}
                ORDER BY rs.source_page ASC, rs.source_position ASC, rs.id ASC;
                """,
                tuple(params),
            ).fetchall()
            return [_row_to_history_point(row) for row in rows]
        finally:
            connection.close()

    def get_filtered_change_log(
        self,
        user_id: str,
        parameter_id: str,
        *,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        include_excluded: bool = False,
        limit: int | None = None,
    ) -> list[TransitionRecord]:
        """Return chronological transitions for (user_id, parameter_id), excluding excluded reports by default."""
        clauses = ["cl.user_id = ?", "rp.user_id = ?", "cl.parameter_id = ?"]
        params: list[Any] = [user_id, user_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
            clauses.append("(cl.previous_report_id IS NULL OR prev.is_excluded = 0)")
        if start_date is not None:
            clauses.append("rp.report_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("rp.report_date <= ?")
            params.append(end_date.isoformat())
        where_sql = " AND ".join(clauses)

        base_select = f"""
            SELECT cl.*
            FROM change_log cl
            JOIN reports rp ON rp.id = cl.report_id
            LEFT JOIN reports prev ON prev.id = cl.previous_report_id
            WHERE {where_sql}
        """
        connection = open_connection(self.db_path)
        try:
            if limit is not None:
                rows = connection.execute(
                    base_select + " ORDER BY rp.report_date DESC, rp.id DESC, cl.id DESC LIMIT ?;",
                    (*params, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = connection.execute(
                    base_select + " ORDER BY rp.report_date ASC, rp.id ASC, cl.id ASC;",
                    tuple(params),
                ).fetchall()
            return [_row_to_transition(row) for row in rows]
        finally:
            connection.close()

    def get_user_test_ids(self, user_id: str) -> list[str]:
        """Return distinct non-null parameter_ids from non-excluded verified results."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT DISTINCT rs.parameter_id FROM results rs "
                "JOIN reports rp ON rp.id = rs.report_id "
                "WHERE rp.user_id = ? AND rp.is_excluded = 0 "
                "AND rs.parameter_id IS NOT NULL AND rs.parse_status = 'VERIFIED' "
                "ORDER BY rs.parameter_id ASC;",
                (user_id,),
            ).fetchall()
            return [row["parameter_id"] for row in rows]
        finally:
            connection.close()

    def get_user_test_history(self, user_id: str, test_id: str) -> list[HistoryPoint]:
        """Return verified, non-excluded chronological history for one parameter_id."""
        return self.get_test_history(
            user_id, test_id, include_excluded=False, verified_only=True
        )

    def get_all_user_test_histories(
        self, user_id: str
    ) -> dict[str, list[HistoryPoint]]:
        """Batch-load chronological verified histories for all user parameters in one query."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                SELECT_ALL_USER_HISTORIES_SQL, (user_id,)
            ).fetchall()
            grouped: dict[str, list[HistoryPoint]] = {}
            for row in rows:
                point = _row_to_history_point(row)
                if point.parameter_id is None:
                    continue
                grouped.setdefault(point.parameter_id, []).append(point)
            return grouped
        finally:
            connection.close()

    def get_all_user_test_profiles(self, user_id: str) -> dict[str, TestProfile]:
        """Batch-load all stored TestProfile records for user_id keyed by parameter_id."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT * FROM test_profiles WHERE user_id = ?;", (user_id,)
            ).fetchall()
            return {row["parameter_id"]: _row_to_profile(row) for row in rows}
        finally:
            connection.close()

    def replace_derived_memory(
        self,
        user_id: str,
        profiles: list[TestProfile],
        transitions: list[TransitionRecord],
    ) -> None:
        """Atomically replace all derived profiles and transitions for a user."""
        connection = open_connection(self.db_path)
        try:
            with connection:
                connection.execute(
                    "DELETE FROM test_profiles WHERE user_id = ?;", (user_id,)
                )
                connection.execute(
                    "DELETE FROM change_log WHERE user_id = ?;",
                    (user_id,),
                )
                for profile in profiles:
                    _insert_profile_row(connection, profile)
                for transition in transitions:
                    if transition.user_id is None:
                        transition = transition.model_copy(update={"user_id": user_id})
                    _insert_transition_row(connection, transition)
        finally:
            connection.close()

    def get_test_profile(self, user_id: str, test_id: str) -> TestProfile | None:
        """Return the stored TestProfile for (user_id, parameter_id), or None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM test_profiles WHERE user_id = ? AND parameter_id = ?;",
                (user_id, test_id),
            ).fetchone()
            return _row_to_profile(row) if row is not None else None
        finally:
            connection.close()

    def get_change_log(
        self, user_id: str, test_id: str | None = None
    ) -> list[TransitionRecord]:
        """Return chronological transition records for a user, optionally by parameter_id."""
        connection = open_connection(self.db_path)
        try:
            base_sql = (
                "SELECT cl.* FROM change_log cl "
                "JOIN reports rp ON rp.id = cl.report_id "
                "WHERE cl.user_id = ? "
            )
            if test_id is not None:
                rows = connection.execute(
                    base_sql
                    + "AND cl.parameter_id = ? ORDER BY rp.report_date ASC, rp.id ASC, cl.id ASC;",
                    (user_id, test_id),
                ).fetchall()
            else:
                rows = connection.execute(
                    base_sql + "ORDER BY rp.report_date ASC, rp.id ASC, cl.id ASC;",
                    (user_id,),
                ).fetchall()
            return [_row_to_transition(row) for row in rows]
        finally:
            connection.close()

    def save_explanation_notes(
        self, user_id: str, notes: list[ExplanationNoteCreate]
    ) -> list[int]:
        """Atomically persist accepted explanation notes with idempotency check."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        connection = open_connection(self.db_path)
        note_ids: list[int] = []
        try:
            # BEGIN IMMEDIATE acquires a write lock upfront so concurrent
            # requests cannot race between the idempotency SELECT and INSERT.
            connection.execute("BEGIN IMMEDIATE;")
            try:
                for note in notes:
                    if note.user_id != user_id:
                        raise ReportNotFoundError(
                            "User ID mismatch for explanation note."
                        )
                    required_ids = list({note.report_id, *note.report_ids})
                    placeholders = ", ".join("?" for _ in required_ids)
                    owned_rows = connection.execute(
                        f"SELECT id FROM reports WHERE user_id = ? AND id IN ({placeholders});",
                        (user_id, *required_ids),
                    ).fetchall()
                    if len(owned_rows) != len(required_ids):
                        raise ReportNotFoundError(
                            f"One or more report IDs not found for user '{user_id}'."
                        )
                    existing_rows = connection.execute(
                        "SELECT * FROM analysis_notes WHERE report_id = ?;",
                        (note.report_id,),
                    ).fetchall()
                    matched_id = None
                    for existing in existing_rows:
                        parsed = _try_row_to_explanation_note(existing)
                        if parsed is None:
                            continue
                        if (
                            parsed.user_id == user_id
                            and parsed.test_id == note.test_id
                            and parsed.context_fingerprint == note.context_fingerprint
                            and parsed.source == note.source
                            and parsed.narrative == note.narrative
                        ):
                            matched_id = parsed.id
                            break
                    if matched_id is not None:
                        note_ids.append(matched_id)
                        continue
                    summary_json = json.dumps(
                        {
                            "schema_version": note.schema_version,
                            "user_id": note.user_id,
                            "test_id": note.test_id,
                            "narrative": note.narrative,
                            "source": note.source,
                            "retried": note.retried,
                            "validation_status": note.validation_status,
                            "warnings": note.warnings,
                            "report_ids": note.report_ids,
                            "context_fingerprint": note.context_fingerprint,
                            "error_category": note.error_category,
                        }
                    )
                    note_ids.append(
                        _insert_analysis_note_row(
                            connection,
                            note.report_id,
                            summary_json,
                            note.model_name,
                            now_iso,
                        )
                    )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            return note_ids
        finally:
            connection.close()

    def get_latest_explanation(
        self, user_id: str, test_id: str
    ) -> StoredExplanationNote | None:
        """Return the most recent stored explanation note for (user_id, test_id)."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT an.* FROM analysis_notes an "
                "JOIN reports rp ON rp.id = an.report_id "
                "WHERE rp.user_id = ? ORDER BY an.id DESC;",
                (user_id,),
            ).fetchall()
            for row in rows:
                note = _try_row_to_explanation_note(row)
                if (
                    note is not None
                    and note.user_id == user_id
                    and note.test_id == test_id
                ):
                    return note
            return None
        finally:
            connection.close()

    def get_explanations_for_report(
        self, user_id: str, report_id: int
    ) -> list[StoredExplanationNote]:
        """Return all stored explanation notes associated with (user_id, report_id)."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT an.* FROM analysis_notes an "
                "JOIN reports rp ON rp.id = an.report_id "
                "WHERE rp.user_id = ? AND an.report_id = ? ORDER BY an.id ASC;",
                (user_id, report_id),
            ).fetchall()
            notes: list[StoredExplanationNote] = []
            for row in rows:
                note = _try_row_to_explanation_note(row)
                if note is not None and note.user_id == user_id:
                    notes.append(note)
            return notes
        finally:
            connection.close()

    def get_explanation_history(
        self, user_id: str, test_id: str, source: str | None = None
    ) -> list[StoredExplanationNote]:
        """Return chronological stored explanation notes for (user_id, test_id)."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT an.* FROM analysis_notes an "
                "JOIN reports rp ON rp.id = an.report_id "
                "WHERE rp.user_id = ? ORDER BY an.id ASC;",
                (user_id,),
            ).fetchall()
            notes: list[StoredExplanationNote] = []
            for row in rows:
                note = _try_row_to_explanation_note(row)
                if note is None or note.user_id != user_id or note.test_id != test_id:
                    continue
                if source is not None and note.source != source:
                    continue
                notes.append(note)
            return notes
        finally:
            connection.close()

    def are_report_ids_active(self, user_id: str, report_ids: list[int]) -> bool:
        """Return True when all report_ids exist for user_id and are not excluded."""
        if not report_ids:
            return False
        connection = open_connection(self.db_path)
        try:
            placeholders = ", ".join("?" for _ in report_ids)
            rows = connection.execute(
                f"SELECT id FROM reports WHERE user_id = ? AND is_excluded = 0 "
                f"AND id IN ({placeholders});",
                (user_id, *report_ids),
            ).fetchall()
            active_ids = {row["id"] for row in rows}
            return all(rid in active_ids for rid in report_ids)
        finally:
            connection.close()

    def get_explanation_by_id(
        self, user_id: str, explanation_id: int
    ) -> StoredExplanationNote | None:
        """Return one explanation note by id if owned by user_id, else None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT an.* FROM analysis_notes an "
                "JOIN reports rp ON rp.id = an.report_id "
                "WHERE rp.user_id = ? AND an.id = ?;",
                (user_id, explanation_id),
            ).fetchone()
            if row is None:
                return None
            note = _try_row_to_explanation_note(row)
            if note is None or note.user_id != user_id:
                return None
            return note
        finally:
            connection.close()

    def create_user(
        self,
        user_id: str,
        email: str,
        full_name: str,
        password_hash: str,
    ) -> StoredUser:
        """Persist a new user account."""
        created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        connection = open_connection(self.db_path)
        try:
            with connection:
                connection.execute(
                    "INSERT INTO users (id, email, full_name, password_hash, is_active, created_at) "
                    "VALUES (?, ?, ?, ?, 1, ?);",
                    (user_id, email, full_name, password_hash, created_at),
                )
            return StoredUser(
                id=user_id,
                email=email,
                full_name=full_name,
                password_hash=password_hash,
                is_active=True,
                created_at=datetime.datetime.fromisoformat(created_at),
            )
        finally:
            connection.close()

    def get_user_by_email(self, email: str) -> StoredUser | None:
        """Return user matching normalized email or None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM users WHERE email = ?;", (email,)
            ).fetchone()
            if row is None:
                return None
            return StoredUser(
                id=row["id"],
                email=row["email"],
                full_name=row["full_name"],
                password_hash=row["password_hash"],
                is_active=bool(row["is_active"]),
                created_at=datetime.datetime.fromisoformat(row["created_at"]),
            )
        finally:
            connection.close()

    def get_user_by_id(self, user_id: str) -> StoredUser | None:
        """Return user matching user_id or None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM users WHERE id = ?;", (user_id,)
            ).fetchone()
            if row is None:
                return None
            return StoredUser(
                id=row["id"],
                email=row["email"],
                full_name=row["full_name"],
                password_hash=row["password_hash"],
                is_active=bool(row["is_active"]),
                created_at=datetime.datetime.fromisoformat(row["created_at"]),
            )
        finally:
            connection.close()

    def create_session(
        self,
        token_hash: str,
        user_id: str,
        expires_at: datetime.datetime,
    ) -> StoredSession:
        """Persist a new hashed session token."""
        created_at = datetime.datetime.now(datetime.timezone.utc)
        connection = open_connection(self.db_path)
        try:
            with connection:
                connection.execute(
                    "INSERT INTO user_sessions (token_hash, user_id, expires_at, created_at, revoked_at) "
                    "VALUES (?, ?, ?, ?, NULL);",
                    (
                        token_hash,
                        user_id,
                        expires_at.isoformat(),
                        created_at.isoformat(),
                    ),
                )
            return StoredSession(
                token_hash=token_hash,
                user_id=user_id,
                expires_at=expires_at,
                created_at=created_at,
                revoked_at=None,
            )
        finally:
            connection.close()

    def get_active_session(
        self, token_hash: str, now: datetime.datetime
    ) -> StoredSession | None:
        """Return active, non-expired, non-revoked session or None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM user_sessions WHERE token_hash = ? AND revoked_at IS NULL;",
                (token_hash,),
            ).fetchone()
            if row is None:
                return None
            expires_at = datetime.datetime.fromisoformat(row["expires_at"])
            if expires_at <= now:
                return None
            return StoredSession(
                token_hash=row["token_hash"],
                user_id=row["user_id"],
                expires_at=expires_at,
                created_at=datetime.datetime.fromisoformat(row["created_at"]),
                revoked_at=None,
            )
        finally:
            connection.close()

    def revoke_session(self, token_hash: str) -> bool:
        """Revoke an active session token; return True if a row was updated."""
        revoked_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        connection = open_connection(self.db_path)
        try:
            with connection:
                cursor = connection.execute(
                    "UPDATE user_sessions SET revoked_at = ? "
                    "WHERE token_hash = ? AND revoked_at IS NULL;",
                    (revoked_at, token_hash),
                )
                return cursor.rowcount > 0
        finally:
            connection.close()

    def save_report_explanation(
        self, user_id: str, note: ReportExplanationCreate
    ) -> int:
        """Persist a report-level explanation after verifying ownership of all report IDs."""
        if note.user_id != user_id:
            raise ValueError("Report explanation user_id mismatch.")
        created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        owned_check_ids = sorted({note.report_id, *note.report_ids})
        connection = open_connection(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE;")
            try:
                placeholders = ", ".join("?" for _ in owned_check_ids)
                owned_rows = connection.execute(
                    f"SELECT id FROM reports WHERE user_id = ? AND id IN ({placeholders});",
                    (user_id, *owned_check_ids),
                ).fetchall()
                if len({row["id"] for row in owned_rows}) != len(owned_check_ids):
                    raise ReportNotFoundError(
                        "Report explanation references an unknown or unauthorized report."
                    )
                existing_latest = connection.execute(
                    "SELECT id, context_fingerprint, source FROM report_explanations "
                    "WHERE user_id = ? AND report_id = ? ORDER BY id DESC LIMIT 1;",
                    (user_id, note.report_id),
                ).fetchone()
                if (
                    existing_latest is not None
                    and existing_latest["context_fingerprint"]
                    == note.context_fingerprint
                    and existing_latest["source"] == note.source
                ):
                    connection.commit()
                    return int(existing_latest["id"])
                cursor = connection.execute(
                    "INSERT INTO report_explanations ("
                    "user_id, report_id, report_label, summary_text, source, retried, "
                    "validation_status, warnings_json, findings_json, report_ids_json, "
                    "context_fingerprint, model_name, schema_version, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);",
                    (
                        user_id,
                        note.report_id,
                        note.report_label,
                        note.summary_text,
                        note.source,
                        int(note.retried),
                        note.validation_status,
                        json.dumps(note.warnings),
                        json.dumps(note.findings),
                        json.dumps(note.report_ids),
                        note.context_fingerprint,
                        note.model_name,
                        note.schema_version,
                        created_at,
                    ),
                )
                connection.commit()
                return int(cursor.lastrowid)
            except Exception:
                connection.rollback()
                raise
        finally:
            connection.close()

    # --- Day 3B: Deterministic Longitudinal Query Helpers ---

    def query_parameter_history(
        self,
        user_id: str,
        parameter_id: str,
        *,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        include_excluded: bool = False,
        verified_only: bool = True,
        limit: int | None = None,
    ) -> list[HistoryPoint]:
        """Return chronological observations for (user_id, parameter_id) with date/limit filters.

        Includes inactive historical parameters (does not filter parameter_registry.is_active).
        When `limit` is provided, returns the latest `limit` observations in chronological order.
        """
        clauses = ["rp.user_id = ?", "rs.parameter_id = ?"]
        params: list[Any] = [user_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
        if verified_only:
            clauses.append("rs.parse_status = 'VERIFIED'")
        if start_date is not None:
            clauses.append("rp.report_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("rp.report_date <= ?")
            params.append(end_date.isoformat())

        where_sql = " AND ".join(clauses)
        base_select = f"""
            SELECT
                rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
                rp.file_name, rp.date_source,
                rs.id AS result_id, rs.parameter_id, rs.original_name,
                COALESCE(pr.canonical_name, rs.canonical_name) AS canonical_name,
                pr.canonical_unit,
                rs.value, rs.value_text, rs.value_canonical,
                rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
                rs.ref_low_canonical, rs.ref_high_canonical,
                rs.ref_low_inclusive, rs.ref_high_inclusive,
                rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical,
                rs.source_page, rs.source_position, rs.source_method, rs.source_raw_text
            FROM results rs
            JOIN reports rp ON rp.id = rs.report_id
            LEFT JOIN parameter_registry pr ON pr.parameter_id = rs.parameter_id
            WHERE {where_sql}
        """

        connection = open_connection(self.db_path)
        try:
            if limit is not None:
                rows = connection.execute(
                    base_select
                    + " ORDER BY rp.report_date DESC, rp.id DESC, rs.source_page DESC, rs.source_position DESC LIMIT ?;",
                    (*params, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = connection.execute(
                    base_select
                    + " ORDER BY rp.report_date ASC, rp.id ASC, rs.source_page ASC, rs.source_position ASC;",
                    tuple(params),
                ).fetchall()
            return [_row_to_history_point(row) for row in rows]
        finally:
            connection.close()

    def get_report_observation_for_parameter(
        self,
        user_id: str,
        report_id: int,
        parameter_id: str,
        *,
        include_excluded: bool = False,
        verified_only: bool = True,
    ) -> list[HistoryPoint]:
        """Return observations for (user_id, report_id, parameter_id) in deterministic order."""
        clauses = ["rp.user_id = ?", "rp.id = ?", "rs.parameter_id = ?"]
        params: list[Any] = [user_id, report_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
        if verified_only:
            clauses.append("rs.parse_status = 'VERIFIED'")
        where_sql = " AND ".join(clauses)

        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                f"""
                SELECT
                    rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
                    rp.file_name, rp.date_source,
                    rs.id AS result_id, rs.parameter_id, rs.original_name,
                    COALESCE(pr.canonical_name, rs.canonical_name) AS canonical_name,
                    pr.canonical_unit,
                    rs.value, rs.value_text, rs.value_canonical,
                    rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
                    rs.ref_low_canonical, rs.ref_high_canonical,
                    rs.ref_low_inclusive, rs.ref_high_inclusive,
                    rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical,
                    rs.source_page, rs.source_position, rs.source_method, rs.source_raw_text
                FROM results rs
                JOIN reports rp ON rp.id = rs.report_id
                LEFT JOIN parameter_registry pr ON pr.parameter_id = rs.parameter_id
                WHERE {where_sql}
                ORDER BY rs.source_page ASC, rs.source_position ASC, rs.id ASC;
                """,
                tuple(params),
            ).fetchall()
            return [_row_to_history_point(row) for row in rows]
        finally:
            connection.close()

    def get_filtered_change_log(
        self,
        user_id: str,
        parameter_id: str,
        *,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        include_excluded: bool = False,
        limit: int | None = None,
    ) -> list[TransitionRecord]:
        """Return chronological transitions for (user_id, parameter_id), excluding excluded reports by default."""
        clauses = ["cl.user_id = ?", "rp.user_id = ?", "cl.parameter_id = ?"]
        params: list[Any] = [user_id, user_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
            clauses.append("(cl.previous_report_id IS NULL OR prev.is_excluded = 0)")
        if start_date is not None:
            clauses.append("rp.report_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("rp.report_date <= ?")
            params.append(end_date.isoformat())
        where_sql = " AND ".join(clauses)

        base_select = f"""
            SELECT cl.*
            FROM change_log cl
            JOIN reports rp ON rp.id = cl.report_id
            LEFT JOIN reports prev ON prev.id = cl.previous_report_id
            WHERE {where_sql}
        """
        connection = open_connection(self.db_path)
        try:
            if limit is not None:
                rows = connection.execute(
                    base_select + " ORDER BY rp.report_date DESC, rp.id DESC, cl.id DESC LIMIT ?;",
                    (*params, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = connection.execute(
                    base_select + " ORDER BY rp.report_date ASC, rp.id ASC, cl.id ASC;",
                    tuple(params),
                ).fetchall()
            return [_row_to_transition(row) for row in rows]
        finally:
            connection.close()

    def get_latest_report_explanation(
        self, user_id: str, report_id: int
    ) -> StoredReportExplanation | None:
        """Return the most recent report-level explanation for (user_id, report_id)."""
        history = self.get_report_explanation_history(user_id, report_id)
        return history[0] if history else None

    def get_report_explanation_history(
        self, user_id: str, report_id: int
    ) -> list[StoredReportExplanation]:
        """Return all report-level explanation versions (newest first) for (user_id, report_id)."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT re.* FROM report_explanations re "
                "JOIN reports rp ON rp.id = re.report_id "
                "WHERE rp.user_id = ? AND re.user_id = ? AND re.report_id = ? "
                "ORDER BY re.id DESC;",
                (user_id, user_id, report_id),
            ).fetchall()
            return [_row_to_report_explanation(row) for row in rows]
        finally:
            connection.close()

    def get_report_explanation(
        self, user_id: str, explanation_id: int
    ) -> StoredReportExplanation | None:
        """Return one report-level explanation by id if owned by user_id, else None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT re.* FROM report_explanations re "
                "JOIN reports rp ON rp.id = re.report_id "
                "WHERE rp.user_id = ? AND re.user_id = ? AND re.id = ?;",
                (user_id, user_id, explanation_id),
            ).fetchone()
            return _row_to_report_explanation(row) if row is not None else None
        finally:
            connection.close()

    def get_report_explanations_for_user(
        self, user_id: str
    ) -> list[StoredReportExplanation]:
        """Return all report-level explanations owned by user_id (newest first)."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT re.* FROM report_explanations re "
                "JOIN reports rp ON rp.id = re.report_id "
                "WHERE rp.user_id = ? AND re.user_id = ? "
                "ORDER BY re.id DESC;",
                (user_id, user_id),
            ).fetchall()
            return [_row_to_report_explanation(row) for row in rows]
        finally:
            connection.close()

    # --- Parameter Registry CRUD & Resolution ---

    def list_parameters(self, active_only: bool = True) -> list[ParameterRegistryEntry]:
        """Return canonical parameters from parameter_registry."""
        connection = open_connection(self.db_path)
        try:
            sql = "SELECT * FROM parameter_registry"
            if active_only:
                sql += " WHERE is_active = 1"
            sql += " ORDER BY parameter_id ASC;"
            rows = connection.execute(sql).fetchall()
            return [_row_to_parameter_entry(row) for row in rows]
        finally:
            connection.close()

    def get_parameter(self, parameter_id: str) -> ParameterRegistryEntry | None:
        """Return one parameter_registry row by parameter_id, or None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM parameter_registry WHERE parameter_id = ?;",
                (parameter_id,),
            ).fetchone()
            return _row_to_parameter_entry(row) if row is not None else None
        finally:
            connection.close()

    def upsert_parameter(self, entry: ParameterRegistryEntry) -> None:
        """Insert or update a canonical parameter in parameter_registry."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        created_iso = (
            entry.created_at.isoformat() if entry.created_at is not None else now_iso
        )
        connection = open_connection(self.db_path)
        try:
            with connection:
                connection.execute(
                    """
                    INSERT INTO parameter_registry (
                        parameter_id, canonical_name, display_name, category,
                        canonical_unit, plausible_min, plausible_max, is_active,
                        registry_version, parameter_metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(parameter_id) DO UPDATE SET
                        canonical_name = excluded.canonical_name,
                        display_name = excluded.display_name,
                        category = excluded.category,
                        canonical_unit = excluded.canonical_unit,
                        plausible_min = excluded.plausible_min,
                        plausible_max = excluded.plausible_max,
                        is_active = excluded.is_active,
                        registry_version = excluded.registry_version,
                        parameter_metadata_json = excluded.parameter_metadata_json,
                        updated_at = excluded.updated_at;
                    """,
                    (
                        entry.parameter_id,
                        entry.canonical_name,
                        entry.display_name,
                        entry.category,
                        entry.canonical_unit,
                        entry.plausible_min,
                        entry.plausible_max,
                        int(entry.is_active),
                        entry.registry_version,
                        json.dumps(entry.parameter_metadata),
                        created_iso,
                        now_iso,
                    ),
                )
        finally:
            connection.close()

    def deactivate_parameter(self, parameter_id: str) -> bool:
        """Soft-deactivate a parameter instead of deleting historical references."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        connection = open_connection(self.db_path)
        try:
            with connection:
                cursor = connection.execute(
                    "UPDATE parameter_registry SET is_active = 0, updated_at = ? "
                    "WHERE parameter_id = ? AND is_active = 1;",
                    (now_iso, parameter_id),
                )
                return cursor.rowcount > 0
        finally:
            connection.close()

    def resolve_parameter_aliases(
        self, raw_name: str, active_only: bool = True
    ) -> list[ParameterRegistryEntry]:
        """Return all candidate parameter_registry entries matching normalized alias."""
        norm = normalize_test_name(raw_name)
        if not norm:
            return []
        connection = open_connection(self.db_path)
        try:
            sql = (
                "SELECT pr.* FROM parameter_registry pr "
                "JOIN parameter_aliases pa ON pa.parameter_id = pr.parameter_id "
                "WHERE pa.alias_normalized = ?"
            )
            if active_only:
                sql += " AND pr.is_active = 1"
            sql += " ORDER BY pr.parameter_id ASC;"
            rows = connection.execute(sql, (norm,)).fetchall()
            return [_row_to_parameter_entry(row) for row in rows]
        finally:
            connection.close()

    def get_unit_conversions(self, parameter_id: str) -> list[UnitConversionEntry]:
        """Return all unit conversion rules for a canonical parameter."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT * FROM unit_conversions WHERE parameter_id = ? ORDER BY id ASC;",
                (parameter_id,),
            ).fetchall()
            return [
                UnitConversionEntry(
                    id=row["id"],
                    parameter_id=row["parameter_id"],
                    unit_raw=row["unit_raw"],
                    unit_normalized_key=row["unit_normalized_key"],
                    scale_factor=row["scale_factor"],
                    offset_value=row["offset_value"],
                )
                for row in rows
            ]
        finally:
            connection.close()

    def resolve_unit_conversion(
        self, parameter_id: str, unit_text: str
    ) -> UnitConversionEntry | None:
        """Return the matching UnitConversionEntry for (parameter_id, unit_text), or None."""
        key = normalize_unit_key(unit_text)
        if not key:
            return None
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM unit_conversions "
                "WHERE parameter_id = ? AND unit_normalized_key = ?;",
                (parameter_id, key),
            ).fetchone()
            if row is None:
                return None
            return UnitConversionEntry(
                id=row["id"],
                parameter_id=row["parameter_id"],
                unit_raw=row["unit_raw"],
                unit_normalized_key=row["unit_normalized_key"],
                scale_factor=row["scale_factor"],
                offset_value=row["offset_value"],
            )
        finally:
            connection.close()

    def get_legacy_parameter_mappings(self) -> list[LegacyParameterMappingEntry]:
        """Return all legacy_parameter_mapping audit records."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT * FROM legacy_parameter_mapping ORDER BY legacy_test_id ASC;"
            ).fetchall()
            return [
                LegacyParameterMappingEntry(
                    legacy_test_id=row["legacy_test_id"],
                    canonical_parameter_id=row["canonical_parameter_id"],
                    mapping_status=row["mapping_status"],
                    mapping_source=row["mapping_source"],
                    review_metadata=json.loads(row["review_metadata_json"]),
                    migrated_at=datetime.datetime.fromisoformat(row["migrated_at"]),
                )
                for row in rows
            ]
        finally:
            connection.close()

    def get_active_catalog_entries(
        self, active_only: bool = True
    ) -> list[CatalogEntry]:
        """Load runtime parameter definitions, aliases, and conversions from SQLite."""
        connection = open_connection(self.db_path)
        try:
            sql = "SELECT * FROM parameter_registry"
            if active_only:
                sql += " WHERE is_active = 1"
            sql += " ORDER BY parameter_id ASC;"
            param_rows = connection.execute(sql).fetchall()

            alias_rows = connection.execute(
                "SELECT parameter_id, alias_raw FROM parameter_aliases ORDER BY id ASC;"
            ).fetchall()
            aliases_by_pid: dict[str, list[str]] = {}
            for row in alias_rows:
                aliases_by_pid.setdefault(row["parameter_id"], []).append(
                    row["alias_raw"]
                )

            conv_rows = connection.execute(
                "SELECT parameter_id, unit_raw, scale_factor, offset_value "
                "FROM unit_conversions ORDER BY id ASC;"
            ).fetchall()
            convs_by_pid: dict[str, list[UnitAlias]] = {}
            for row in conv_rows:
                convs_by_pid.setdefault(row["parameter_id"], []).append(
                    UnitAlias(
                        text=row["unit_raw"],
                        factor=float(row["scale_factor"]),
                        offset_value=float(row["offset_value"]),
                    )
                )

            entries: list[CatalogEntry] = []
            for row in param_rows:
                pid = row["parameter_id"]
                entries.append(
                    CatalogEntry(
                        parameter_id=pid,
                        canonical_name=row["canonical_name"],
                        category=row["category"],
                        aliases=aliases_by_pid.get(pid, []),
                        canonical_unit=row["canonical_unit"],
                        unit_aliases=convs_by_pid.get(pid, []),
                        plausible_min=(
                            float(row["plausible_min"])
                            if row["plausible_min"] is not None
                            else float("-inf")
                        ),
                        plausible_max=(
                            float(row["plausible_max"])
                            if row["plausible_max"] is not None
                            else float("inf")
                        ),
                    )
                )
            return entries
        finally:
            connection.close()

    # --- Day 3A: Human Review & Parameter Resolution ---

    def get_review_queue(
        self,
        user_id: str,
        report_id: int | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ReviewQueueItem], int, int, int]:
        """Return (items, total_items, reports_needing_review, mappable_items) for user_id."""
        connection = open_connection(self.db_path)
        try:
            where_clauses = ["rp.user_id = ?", "rs.parse_status = 'NEEDS_REVIEW'"]
            params: list[Any] = [user_id]
            if report_id is not None:
                where_clauses.append("rp.id = ?")
                params.append(report_id)
            where_sql = " AND ".join(where_clauses)

            rows = connection.execute(
                f"""
                SELECT
                    rp.id AS report_id, rp.report_date, rp.file_name, rp.lab_name,
                    rp.processing_status,
                    rs.id AS result_id, rs.original_name, rs.parameter_id, rs.canonical_name,
                    rs.value, rs.value_text, rs.unit, rs.ref_original_text,
                    rs.status, rs.lab_flag, rs.parse_status, rs.review_reasons,
                    rs.source_page, rs.source_position, rs.source_method, rs.source_raw_text
                FROM results rs
                JOIN reports rp ON rp.id = rs.report_id
                WHERE {where_sql}
                ORDER BY rp.report_date DESC, rp.id DESC, rs.source_page ASC, rs.source_position ASC;
                """,
                tuple(params),
            ).fetchall()

            all_items: list[ReviewQueueItem] = []
            mappable_count = 0
            for row in rows:
                reasons = json.loads(row["review_reasons"])
                p_status = ParseStatus(row["parse_status"])
                can_confirm = _can_confirm_parameter(
                    row["parameter_id"], p_status, reasons
                )
                if can_confirm:
                    mappable_count += 1
                all_items.append(
                    ReviewQueueItem(
                        report_id=row["report_id"],
                        report_date=datetime.date.fromisoformat(row["report_date"]),
                        file_name=row["file_name"],
                        lab_name=row["lab_name"],
                        processing_status=row["processing_status"],
                        result_id=row["result_id"],
                        original_name=row["original_name"],
                        parameter_id=row["parameter_id"],
                        canonical_name=row["canonical_name"],
                        value=row["value"],
                        value_text=row["value_text"],
                        unit=row["unit"],
                        ref_original_text=row["ref_original_text"],
                        status=ResultStatus(row["status"]),
                        lab_flag=row["lab_flag"],
                        parse_status=p_status,
                        review_reasons=reasons,
                        source_page=row["source_page"],
                        source_position=row["source_position"],
                        source_method=ExtractionMethod(row["source_method"]),
                        source_raw_text=row["source_raw_text"],
                        can_confirm_parameter=can_confirm,
                    )
                )

            reports_needing_review = int(
                connection.execute(
                    "SELECT COUNT(*) FROM reports WHERE user_id = ? AND processing_status = 'needs_review';",
                    (user_id,),
                ).fetchone()[0]
            )
            total_items = len(all_items)
            start = (page - 1) * page_size
            paged = all_items[start : start + page_size]
            return paged, total_items, reports_needing_review, mappable_count
        finally:
            connection.close()

    def search_parameters(
        self, query: str = "", active_only: bool = True, limit: int = 50
    ) -> list[CatalogEntry]:
        """Search active canonical parameters by ID, name, category, or alias."""
        entries = self.get_active_catalog_entries(active_only=active_only)
        cleaned = query.strip().lower()
        if not cleaned:
            return entries[:limit]

        norm_q = normalize_test_name(query)
        matched: list[CatalogEntry] = []
        for entry in entries:
            haystack = " ".join(
                [
                    entry.parameter_id.lower(),
                    entry.canonical_name.lower(),
                    entry.category.lower(),
                    *(a.lower() for a in entry.aliases),
                ]
            )
            if cleaned in haystack or (
                norm_q
                and any(norm_q in normalize_test_name(a) for a in entry.aliases)
            ):
                matched.append(entry)
                if len(matched) >= limit:
                    break
        return matched

    def get_suggested_parameters(
        self, raw_name: str, unit_text: str = ""
    ) -> list[CatalogEntry]:
        """Return deterministic candidate CatalogEntry matches from SQLite registry."""
        active_catalog = self.get_active_catalog_entries(active_only=True)
        exact_or_unit = find_catalog_matches(raw_name, unit_text, active_catalog)
        if exact_or_unit:
            return exact_or_unit

        norm_name = normalize_test_name(raw_name)
        if not norm_name:
            return []
        tokens = set(norm_name.split())
        secondary: list[CatalogEntry] = []
        for entry in active_catalog:
            cand_strings = [entry.canonical_name, *entry.aliases]
            if any(
                norm_name in normalize_test_name(s)
                or normalize_test_name(s) in norm_name
                or len(tokens & set(normalize_test_name(s).split())) >= 1
                and len(tokens) > 0
                and any(len(t) >= 3 for t in tokens & set(normalize_test_name(s).split()))
                for s in cand_strings
            ):
                secondary.append(entry)
        return secondary[:10]

    def get_review_events(
        self,
        user_id: str,
        report_id: int | None = None,
        result_id: int | None = None,
    ) -> list[ResultReviewEvent]:
        """Return append-only review events owned by user_id (newest first)."""
        connection = open_connection(self.db_path)
        try:
            clauses = ["ev.user_id = ?", "rp.user_id = ?"]
            params: list[Any] = [user_id, user_id]
            if report_id is not None:
                clauses.append("ev.report_id = ?")
                params.append(report_id)
            if result_id is not None:
                clauses.append("ev.result_id = ?")
                params.append(result_id)
            where_sql = " AND ".join(clauses)
            rows = connection.execute(
                f"""
                SELECT ev.*
                FROM result_review_events ev
                JOIN reports rp ON rp.id = ev.report_id
                WHERE {where_sql}
                ORDER BY ev.id DESC;
                """,
                tuple(params),
            ).fetchall()
            return [_row_to_review_event(row) for row in rows]
        finally:
            connection.close()

    def _rebuild_derived_memory_in_tx(
        self, connection: sqlite3.Connection, user_id: str
    ) -> None:
        """Rebuild test_profiles and change_log inside an active write transaction."""
        rows = connection.execute(SELECT_ALL_USER_HISTORIES_SQL, (user_id,)).fetchall()
        grouped: dict[str, list[HistoryPoint]] = {}
        for row in rows:
            point = _row_to_history_point(row)
            if point.parameter_id is None:
                continue
            grouped.setdefault(point.parameter_id, []).append(point)

        profiles: list[TestProfile] = []
        transitions: list[TransitionRecord] = []
        for pid, history in grouped.items():
            if not history or not _filter_usable_history(pid, history):
                continue
            profiles.append(build_test_profile(user_id, pid, history))
            for idx in range(1, len(history)):
                tr = build_transition(history[idx - 1], history[idx])
                if tr is not None:
                    transitions.append(tr.model_copy(update={"user_id": user_id}))

        connection.execute("DELETE FROM test_profiles WHERE user_id = ?;", (user_id,))
        connection.execute("DELETE FROM change_log WHERE user_id = ?;", (user_id,))
        for profile in profiles:
            _insert_profile_row(connection, profile)
        for transition in transitions:
            _insert_transition_row(connection, transition)

    def resolve_result_parameter(
        self,
        user_id: str,
        report_id: int,
        result_id: int,
        parameter_id: str,
        reviewer_note: str = "",
        memory_rebuilder: Any | None = None,
    ) -> tuple[StoredResult, ResultReviewEvent, str]:
        """Atomically confirm a result's parameter_id, audit it, update status, and rebuild memory."""
        catalog_by_id = {
            e.parameter_id: e
            for e in self.get_active_catalog_entries(active_only=False)
        }
        connection = open_connection(self.db_path)
        try:
            connection.execute("BEGIN IMMEDIATE;")
            try:
                report_row = connection.execute(
                    "SELECT id, user_id, extraction_metadata_json FROM reports WHERE id = ?;",
                    (report_id,),
                ).fetchone()
                if report_row is None or report_row["user_id"] != user_id:
                    raise ReportNotFoundError(f"Report #{report_id} not found.")

                res_row = connection.execute(
                    "SELECT * FROM results WHERE id = ? AND report_id = ?;",
                    (result_id, report_id),
                ).fetchone()
                if res_row is None:
                    raise ResultNotFoundError(
                        f"Result #{result_id} not found in report #{report_id}."
                    )

                param_row = connection.execute(
                    "SELECT parameter_id, is_active FROM parameter_registry WHERE parameter_id = ?;",
                    (parameter_id,),
                ).fetchone()
                if param_row is None:
                    raise InvalidParameterError(
                        f"Unknown parameter_id '{parameter_id}'."
                    )
                if not bool(param_row["is_active"]):
                    raise InvalidParameterError(
                        f"Parameter '{parameter_id}' is inactive and cannot be selected."
                    )

                entry = catalog_by_id.get(parameter_id)
                if entry is None:
                    raise InvalidParameterError(
                        f"Parameter '{parameter_id}' could not be loaded from registry."
                    )

                prev_param_id = res_row["parameter_id"]
                prev_parse_status = ParseStatus(res_row["parse_status"])
                prev_reasons = json.loads(res_row["review_reasons"])

                if not _can_confirm_parameter(
                    prev_param_id, prev_parse_status, prev_reasons
                ):
                    raise ResultResolutionConflictError(
                        f"Result #{result_id} is already {prev_parse_status.value} or is not eligible for parameter confirmation."
                    )

                parsed_range = ParsedRange(
                    low=res_row["ref_low"],
                    high=res_row["ref_high"],
                    low_inclusive=bool(res_row["ref_low_inclusive"]),
                    high_inclusive=bool(res_row["ref_high_inclusive"]),
                    range_type=RangeType(res_row["ref_type"]),
                    original_text=res_row["ref_original_text"],
                )
                (
                    unit_norm,
                    val_canon,
                    ref_low_canon,
                    ref_high_canon,
                    new_reasons,
                    new_parse_status,
                ) = revalidate_with_confirmed_parameter(
                    value=res_row["value"],
                    unit_text=res_row["unit"],
                    parsed_range=parsed_range,
                    status=ResultStatus(res_row["status"]),
                    lab_flag=res_row["lab_flag"],
                    existing_reasons=prev_reasons,
                    entry=entry,
                )

                connection.execute(
                    """
                    UPDATE results
                    SET parameter_id = ?,
                        canonical_name = ?,
                        unit_normalized = ?,
                        value_canonical = ?,
                        ref_low_canonical = ?,
                        ref_high_canonical = ?,
                        review_reasons = ?,
                        parse_status = ?
                    WHERE id = ? AND report_id = ?;
                    """,
                    (
                        entry.parameter_id,
                        entry.canonical_name,
                        unit_norm,
                        val_canon,
                        ref_low_canon,
                        ref_high_canon,
                        json.dumps(new_reasons),
                        new_parse_status.value,
                        result_id,
                        report_id,
                    ),
                )

                reviewed_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
                ev_cursor = connection.execute(
                    """
                    INSERT INTO result_review_events (
                        result_id, report_id, user_id,
                        previous_parameter_id, new_parameter_id,
                        previous_parse_status, new_parse_status,
                        previous_review_reasons_json, new_review_reasons_json,
                        reviewer_note, reviewed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        result_id,
                        report_id,
                        user_id,
                        prev_param_id,
                        entry.parameter_id,
                        prev_parse_status.value,
                        new_parse_status.value,
                        json.dumps(prev_reasons),
                        json.dumps(new_reasons),
                        reviewer_note.strip(),
                        reviewed_at,
                    ),
                )
                event_id = int(ev_cursor.lastrowid)

                # Recompute report processing_status using Day 2.1 policy.
                meta = json.loads(report_row["extraction_metadata_json"] or "{}")
                has_unparsed = bool(meta.get("unparsed_rows"))
                total_res = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM results WHERE report_id = ?;",
                        (report_id,),
                    ).fetchone()[0]
                )
                needs_review_res = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM results WHERE report_id = ? AND parse_status = 'NEEDS_REVIEW';",
                        (report_id,),
                    ).fetchone()[0]
                )
                new_proc_status = (
                    "needs_review"
                    if (total_res == 0 or needs_review_res > 0 or has_unparsed)
                    else "processed"
                )
                connection.execute(
                    "UPDATE reports SET processing_status = ? WHERE id = ?;",
                    (new_proc_status, report_id),
                )

                # Rebuild longitudinal memory atomically inside the same transaction.
                if memory_rebuilder is not None:
                    memory_rebuilder(connection, user_id)
                else:
                    self._rebuild_derived_memory_in_tx(connection, user_id)

                updated_res_row = connection.execute(
                    "SELECT * FROM results WHERE id = ?;", (result_id,)
                ).fetchone()
                ev_row = connection.execute(
                    "SELECT * FROM result_review_events WHERE id = ?;", (event_id,)
                ).fetchone()
                connection.commit()
                return (
                    _row_to_result(updated_res_row),
                    _row_to_review_event(ev_row),
                    new_proc_status,
                )
            except Exception:
                connection.rollback()
                raise
        finally:
            connection.close()

    # --- Day 3B: Deterministic Longitudinal Query Helpers ---

    def query_parameter_history(
        self,
        user_id: str,
        parameter_id: str,
        *,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        include_excluded: bool = False,
        verified_only: bool = True,
        limit: int | None = None,
    ) -> list[HistoryPoint]:
        """Return chronological observations for (user_id, parameter_id) with date/limit filters.

        Includes inactive historical parameters (does not filter parameter_registry.is_active).
        When `limit` is provided, returns the latest `limit` observations in chronological order.
        """
        clauses = ["rp.user_id = ?", "rs.parameter_id = ?"]
        params: list[Any] = [user_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
        if verified_only:
            clauses.append("rs.parse_status = 'VERIFIED'")
        if start_date is not None:
            clauses.append("rp.report_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("rp.report_date <= ?")
            params.append(end_date.isoformat())

        where_sql = " AND ".join(clauses)
        base_select = f"""
            SELECT
                rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
                rp.file_name, rp.date_source,
                rs.id AS result_id, rs.parameter_id, rs.original_name,
                COALESCE(pr.canonical_name, rs.canonical_name) AS canonical_name,
                pr.canonical_unit,
                rs.value, rs.value_text, rs.value_canonical,
                rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
                rs.ref_low_canonical, rs.ref_high_canonical,
                rs.ref_low_inclusive, rs.ref_high_inclusive,
                rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical,
                rs.source_page, rs.source_position, rs.source_method, rs.source_raw_text
            FROM results rs
            JOIN reports rp ON rp.id = rs.report_id
            LEFT JOIN parameter_registry pr ON pr.parameter_id = rs.parameter_id
            WHERE {where_sql}
        """

        connection = open_connection(self.db_path)
        try:
            if limit is not None:
                rows = connection.execute(
                    base_select
                    + " ORDER BY rp.report_date DESC, rp.id DESC, rs.source_page DESC, rs.source_position DESC LIMIT ?;",
                    (*params, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = connection.execute(
                    base_select
                    + " ORDER BY rp.report_date ASC, rp.id ASC, rs.source_page ASC, rs.source_position ASC;",
                    tuple(params),
                ).fetchall()
            return [_row_to_history_point(row) for row in rows]
        finally:
            connection.close()

    def get_report_observation_for_parameter(
        self,
        user_id: str,
        report_id: int,
        parameter_id: str,
        *,
        include_excluded: bool = False,
        verified_only: bool = True,
    ) -> list[HistoryPoint]:
        """Return observations for (user_id, report_id, parameter_id) in deterministic order."""
        clauses = ["rp.user_id = ?", "rp.id = ?", "rs.parameter_id = ?"]
        params: list[Any] = [user_id, report_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
        if verified_only:
            clauses.append("rs.parse_status = 'VERIFIED'")
        where_sql = " AND ".join(clauses)

        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                f"""
                SELECT
                    rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
                    rp.file_name, rp.date_source,
                    rs.id AS result_id, rs.parameter_id, rs.original_name,
                    COALESCE(pr.canonical_name, rs.canonical_name) AS canonical_name,
                    pr.canonical_unit,
                    rs.value, rs.value_text, rs.value_canonical,
                    rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
                    rs.ref_low_canonical, rs.ref_high_canonical,
                    rs.ref_low_inclusive, rs.ref_high_inclusive,
                    rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical,
                    rs.source_page, rs.source_position, rs.source_method, rs.source_raw_text
                FROM results rs
                JOIN reports rp ON rp.id = rs.report_id
                LEFT JOIN parameter_registry pr ON pr.parameter_id = rs.parameter_id
                WHERE {where_sql}
                ORDER BY rs.source_page ASC, rs.source_position ASC, rs.id ASC;
                """,
                tuple(params),
            ).fetchall()
            return [_row_to_history_point(row) for row in rows]
        finally:
            connection.close()

    def get_filtered_change_log(
        self,
        user_id: str,
        parameter_id: str,
        *,
        start_date: datetime.date | None = None,
        end_date: datetime.date | None = None,
        include_excluded: bool = False,
        limit: int | None = None,
    ) -> list[TransitionRecord]:
        """Return chronological transitions for (user_id, parameter_id), excluding excluded reports by default."""
        clauses = ["cl.user_id = ?", "rp.user_id = ?", "cl.parameter_id = ?"]
        params: list[Any] = [user_id, user_id, parameter_id]
        if not include_excluded:
            clauses.append("rp.is_excluded = 0")
            clauses.append("(cl.previous_report_id IS NULL OR prev.is_excluded = 0)")
        if start_date is not None:
            clauses.append("rp.report_date >= ?")
            params.append(start_date.isoformat())
        if end_date is not None:
            clauses.append("rp.report_date <= ?")
            params.append(end_date.isoformat())
        where_sql = " AND ".join(clauses)

        base_select = f"""
            SELECT cl.*
            FROM change_log cl
            JOIN reports rp ON rp.id = cl.report_id
            LEFT JOIN reports prev ON prev.id = cl.previous_report_id
            WHERE {where_sql}
        """
        connection = open_connection(self.db_path)
        try:
            if limit is not None:
                rows = connection.execute(
                    base_select + " ORDER BY rp.report_date DESC, rp.id DESC, cl.id DESC LIMIT ?;",
                    (*params, limit),
                ).fetchall()
                rows = list(reversed(rows))
            else:
                rows = connection.execute(
                    base_select + " ORDER BY rp.report_date ASC, rp.id ASC, cl.id ASC;",
                    tuple(params),
                ).fetchall()
            return [_row_to_transition(row) for row in rows]
        finally:
            connection.close()


def _row_to_parameter_entry(row: sqlite3.Row) -> ParameterRegistryEntry:
    return ParameterRegistryEntry(
        parameter_id=row["parameter_id"],
        canonical_name=row["canonical_name"],
        display_name=row["display_name"],
        category=row["category"],
        canonical_unit=row["canonical_unit"],
        plausible_min=row["plausible_min"],
        plausible_max=row["plausible_max"],
        is_active=bool(row["is_active"]),
        registry_version=row["registry_version"],
        parameter_metadata=json.loads(row["parameter_metadata_json"]),
        created_at=datetime.datetime.fromisoformat(row["created_at"]),
        updated_at=datetime.datetime.fromisoformat(row["updated_at"]),
    )


def _can_confirm_parameter(
    parameter_id: str | None,
    parse_status: ParseStatus,
    review_reasons: list[str],
) -> bool:
    """Return True if a result is eligible for Day 3A parameter-mapping confirmation."""
    if parse_status != ParseStatus.NEEDS_REVIEW:
        return False
    return (
        parameter_id is None
        or REASON_UNMAPPED_TEST_NAME in review_reasons
        or REASON_AMBIGUOUS_TEST_NAME in review_reasons
    )


def _row_to_review_event(row: sqlite3.Row) -> ResultReviewEvent:
    return ResultReviewEvent(
        id=row["id"],
        result_id=row["result_id"],
        report_id=row["report_id"],
        user_id=row["user_id"],
        previous_parameter_id=row["previous_parameter_id"],
        new_parameter_id=row["new_parameter_id"],
        previous_parse_status=ParseStatus(row["previous_parse_status"]),
        new_parse_status=ParseStatus(row["new_parse_status"]),
        previous_review_reasons=json.loads(row["previous_review_reasons_json"]),
        new_review_reasons=json.loads(row["new_review_reasons_json"]),
        reviewer_note=row["reviewer_note"],
        reviewed_at=datetime.datetime.fromisoformat(row["reviewed_at"]),
    )


def _row_to_report_explanation(row: sqlite3.Row) -> StoredReportExplanation:
    return StoredReportExplanation(
        id=row["id"],
        report_id=row["report_id"],
        user_id=row["user_id"],
        report_label=row["report_label"],
        summary_text=row["summary_text"],
        source=row["source"],
        retried=bool(row["retried"]),
        validation_status=row["validation_status"],
        warnings=json.loads(row["warnings_json"]),
        findings=json.loads(row["findings_json"]),
        report_ids=json.loads(row["report_ids_json"]),
        context_fingerprint=row["context_fingerprint"],
        model_name=row["model_name"],
        schema_version=row["schema_version"],
        created_at=datetime.datetime.fromisoformat(row["created_at"]),
    )
