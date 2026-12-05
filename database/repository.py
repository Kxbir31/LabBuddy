"""SQLite repository for saving and querying episodic reports and results."""

import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any

from database.connection import open_connection
from database.models import (
    DateSource,
    HistoryPoint,
    StoredReport,
    StoredResult,
    TestProfile,
    TransitionRecord,
)
from database.schema import initialize_schema
from services.errors import DuplicateReportError, ReportNotFoundError
from services.result_schemas import (
    ExtractionMethod,
    ParseOutcome,
    ParseStatus,
    ParsedResult,
    RangeType,
    ResultStatus,
)
from services.schemas import IngestedReport

INSERT_REPORT_SQL = """
INSERT INTO reports (
    user_id, file_hash, file_name, report_date, date_source,
    date_label, lab_name, page_count, uploaded_at, is_excluded
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0);
"""

INSERT_RESULT_SQL = """
INSERT INTO results (
    report_id, original_name, test_id, canonical_name, value, value_text,
    unit, unit_normalized, value_canonical, ref_original_text, ref_type,
    ref_low, ref_high, ref_low_inclusive, ref_high_inclusive,
    ref_low_canonical, ref_high_canonical, status, lab_flag, is_lab_critical,
    parse_status, review_reasons, source_page, source_position,
    source_method, source_raw_text
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

SELECT_HISTORY_SQL = """
SELECT
    rp.id AS report_id, rp.report_date, rp.lab_name, rp.is_excluded,
    rs.id AS result_id, rs.test_id, rs.original_name, rs.value, rs.value_canonical,
    rs.unit, rs.unit_normalized, rs.ref_original_text, rs.ref_type,
    rs.ref_low_canonical, rs.ref_high_canonical,
    rs.ref_low_inclusive, rs.ref_high_inclusive,
    rs.status, rs.parse_status, rs.lab_flag, rs.is_lab_critical
FROM results rs
JOIN reports rp ON rp.id = rs.report_id
WHERE rp.user_id = ? AND rs.test_id = ?
  AND (? = 1 OR rp.is_excluded = 0)
  AND (? = 0 OR rs.parse_status = 'VERIFIED')
ORDER BY rp.report_date ASC, rp.id ASC, rs.source_page ASC, rs.source_position ASC;
"""

INSERT_PROFILE_SQL = """
INSERT INTO test_profiles (
    user_id, test_id, times_seen, times_abnormal, baseline_value_canonical,
    current_status, streak_length, first_abnormal_date, last_abnormal_date,
    last_report_id, watch_state, updated_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""

INSERT_TRANSITION_SQL = """
INSERT INTO change_log (
    report_id, previous_report_id, test_id, label, previous_status,
    current_status, previous_value_canonical, current_value_canonical,
    absolute_change, percent_change, range_differs, created_at
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
"""


def _row_to_report(row: sqlite3.Row) -> StoredReport:
    """Map a SQLite row from reports to StoredReport."""
    return StoredReport(
        id=row["id"], user_id=row["user_id"], file_hash=row["file_hash"],
        file_name=row["file_name"],
        report_date=datetime.date.fromisoformat(row["report_date"]),
        date_source=DateSource(row["date_source"]), date_label=row["date_label"],
        lab_name=row["lab_name"], page_count=row["page_count"],
        uploaded_at=datetime.datetime.fromisoformat(row["uploaded_at"]),
        is_excluded=bool(row["is_excluded"]),
    )


def _row_to_result(row: sqlite3.Row) -> StoredResult:
    """Map a SQLite row from results to StoredResult."""
    return StoredResult(
        id=row["id"], report_id=row["report_id"], original_name=row["original_name"],
        test_id=row["test_id"], canonical_name=row["canonical_name"],
        value=row["value"], value_text=row["value_text"], unit=row["unit"],
        unit_normalized=row["unit_normalized"], value_canonical=row["value_canonical"],
        ref_original_text=row["ref_original_text"], ref_type=RangeType(row["ref_type"]),
        ref_low=row["ref_low"], ref_high=row["ref_high"],
        ref_low_inclusive=bool(row["ref_low_inclusive"]),
        ref_high_inclusive=bool(row["ref_high_inclusive"]),
        ref_low_canonical=row["ref_low_canonical"],
        ref_high_canonical=row["ref_high_canonical"],
        status=ResultStatus(row["status"]), lab_flag=row["lab_flag"],
        is_lab_critical=bool(row["is_lab_critical"]),
        parse_status=ParseStatus(row["parse_status"]),
        review_reasons=json.loads(row["review_reasons"]),
        source_page=row["source_page"], source_position=row["source_position"],
        source_method=ExtractionMethod(row["source_method"]),
        source_raw_text=row["source_raw_text"],
    )


def _row_to_history_point(row: sqlite3.Row) -> HistoryPoint:
    """Map a joined report+result row to HistoryPoint."""
    return HistoryPoint(
        report_id=row["report_id"],
        report_date=datetime.date.fromisoformat(row["report_date"]),
        lab_name=row["lab_name"], result_id=row["result_id"],
        test_id=row["test_id"], original_name=row["original_name"],
        value=row["value"], value_canonical=row["value_canonical"],
        unit=row["unit"], unit_normalized=row["unit_normalized"],
        ref_original_text=row["ref_original_text"], ref_type=RangeType(row["ref_type"]),
        ref_low_canonical=row["ref_low_canonical"],
        ref_high_canonical=row["ref_high_canonical"],
        ref_low_inclusive=bool(row["ref_low_inclusive"]),
        ref_high_inclusive=bool(row["ref_high_inclusive"]),
        status=ResultStatus(row["status"]), parse_status=ParseStatus(row["parse_status"]),
        lab_flag=row["lab_flag"], is_lab_critical=bool(row["is_lab_critical"]),
        is_excluded=bool(row["is_excluded"]),
    )


def _row_to_profile(row: sqlite3.Row) -> TestProfile:
    """Map a SQLite row from test_profiles to TestProfile."""
    first_abn = row["first_abnormal_date"]
    last_abn = row["last_abnormal_date"]
    return TestProfile(
        user_id=row["user_id"], test_id=row["test_id"],
        times_seen=row["times_seen"], times_abnormal=row["times_abnormal"],
        baseline_value_canonical=row["baseline_value_canonical"],
        current_status=ResultStatus(row["current_status"]),
        streak_length=row["streak_length"],
        first_abnormal_date=datetime.date.fromisoformat(first_abn) if first_abn else None,
        last_abnormal_date=datetime.date.fromisoformat(last_abn) if last_abn else None,
        last_report_id=row["last_report_id"],
        watch_state=row["watch_state"],
        updated_at=datetime.datetime.fromisoformat(row["updated_at"]),
    )


def _row_to_transition(row: sqlite3.Row) -> TransitionRecord:
    """Map a SQLite row from change_log to TransitionRecord."""
    return TransitionRecord(
        report_id=row["report_id"],
        previous_report_id=row["previous_report_id"],
        test_id=row["test_id"], label=row["label"],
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
        report_id, result.original_name, result.test_id, result.canonical_name,
        result.value, result.value_text, result.unit, result.unit_normalized,
        result.value_canonical, result.reference.original_text,
        result.reference.range_type.value, result.reference.low, result.reference.high,
        int(result.reference.low_inclusive), int(result.reference.high_inclusive),
        result.ref_low_canonical, result.ref_high_canonical, result.status.value,
        result.lab_flag, int(result.is_lab_critical), result.parse_status.value,
        json.dumps(result.review_reasons), result.source.page_number,
        result.source.position, result.source.method.value, result.source.raw_text,
    )


def _insert_result_row(connection: sqlite3.Connection, row_params: tuple[Any, ...]) -> None:
    """Execute INSERT_RESULT_SQL for a single result row."""
    connection.execute(INSERT_RESULT_SQL, row_params)


def _insert_profile_row(connection: sqlite3.Connection, profile: TestProfile) -> None:
    """Execute INSERT_PROFILE_SQL for a single TestProfile."""
    connection.execute(
        INSERT_PROFILE_SQL,
        (
            profile.user_id, profile.test_id, profile.times_seen,
            profile.times_abnormal, profile.baseline_value_canonical,
            profile.current_status.value, profile.streak_length,
            profile.first_abnormal_date.isoformat() if profile.first_abnormal_date else None,
            profile.last_abnormal_date.isoformat() if profile.last_abnormal_date else None,
            profile.last_report_id, profile.watch_state,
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
            transition.report_id, transition.previous_report_id,
            transition.test_id, transition.label,
            transition.previous_status.value, transition.current_status.value,
            transition.previous_value_canonical, transition.current_value_canonical,
            transition.absolute_change, transition.percent_change,
            int(transition.range_differs), transition.created_at.isoformat(),
        ),
    )


class ReportRepository:
    """Repository for persisting and querying episodic blood reports."""

    def __init__(self, db_path: Path) -> None:
        """Store the database path and ensure the schema is initialized."""
        self.db_path = db_path
        connection = open_connection(self.db_path)
        try:
            initialize_schema(connection)
        finally:
            connection.close()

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
        connection = open_connection(self.db_path)
        try:
            # `with connection:` commits on success and rolls back the whole write on error.
            with connection:
                cursor = connection.execute(
                    INSERT_REPORT_SQL,
                    (
                        user_id, ingested.file_hash, ingested.file_name,
                        report_date.isoformat(), date_source.value, date_label,
                        ingested.metadata.lab_name, ingested.metadata.page_count,
                        uploaded_at,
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

    def delete_all_user_data(self, user_id: str) -> None:
        """Delete all reports (with cascades) and test_profiles for a user."""
        connection = open_connection(self.db_path)
        try:
            with connection:
                connection.execute("DELETE FROM reports WHERE user_id = ?;", (user_id,))
                connection.execute(
                    "DELETE FROM test_profiles WHERE user_id = ?;", (user_id,)
                )
        finally:
            connection.close()

    def get_user_test_ids(self, user_id: str) -> list[str]:
        """Return distinct non-null test_ids from non-excluded verified results."""
        connection = open_connection(self.db_path)
        try:
            rows = connection.execute(
                "SELECT DISTINCT rs.test_id FROM results rs "
                "JOIN reports rp ON rp.id = rs.report_id "
                "WHERE rp.user_id = ? AND rp.is_excluded = 0 "
                "AND rs.test_id IS NOT NULL AND rs.parse_status = 'VERIFIED' "
                "ORDER BY rs.test_id ASC;",
                (user_id,),
            ).fetchall()
            return [row["test_id"] for row in rows]
        finally:
            connection.close()

    def get_user_test_history(self, user_id: str, test_id: str) -> list[HistoryPoint]:
        """Return verified, non-excluded chronological history for one test."""
        return self.get_test_history(
            user_id, test_id, include_excluded=False, verified_only=True
        )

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
                    "DELETE FROM change_log "
                    "WHERE report_id IN (SELECT id FROM reports WHERE user_id = ?) "
                    "OR previous_report_id IN (SELECT id FROM reports WHERE user_id = ?);",
                    (user_id, user_id),
                )
                for profile in profiles:
                    _insert_profile_row(connection, profile)
                for transition in transitions:
                    _insert_transition_row(connection, transition)
        finally:
            connection.close()

    def get_test_profile(self, user_id: str, test_id: str) -> TestProfile | None:
        """Return the stored TestProfile for (user_id, test_id), or None."""
        connection = open_connection(self.db_path)
        try:
            row = connection.execute(
                "SELECT * FROM test_profiles WHERE user_id = ? AND test_id = ?;",
                (user_id, test_id),
            ).fetchone()
            return _row_to_profile(row) if row is not None else None
        finally:
            connection.close()

    def get_change_log(
        self, user_id: str, test_id: str | None = None
    ) -> list[TransitionRecord]:
        """Return chronological transition records for a user, optionally by test_id."""
        connection = open_connection(self.db_path)
        try:
            base_sql = (
                "SELECT cl.* FROM change_log cl "
                "JOIN reports rp ON rp.id = cl.report_id "
                "WHERE rp.user_id = ? "
            )
            if test_id is not None:
                rows = connection.execute(
                    base_sql + "AND cl.test_id = ? ORDER BY rp.report_date ASC, rp.id ASC, cl.id ASC;",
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
