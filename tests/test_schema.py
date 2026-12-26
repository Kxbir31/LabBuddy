"""Tests for database.connection and database.schema."""

from pathlib import Path

from database.connection import open_connection
from database.schema import initialize_schema

EXPECTED_TABLES = {
    "users",
    "user_sessions",
    "parameter_registry",
    "parameter_aliases",
    "unit_conversions",
    "legacy_parameter_mapping",
    "reports",
    "results",
    "change_log",
    "test_profiles",
    "analysis_notes",
    "report_explanations",
    "result_review_events",
    "user_reset_operations",
    "user_mutation_gates",
    "user_mutation_permits",
}


def test_initialize_schema_is_idempotent_and_sets_version(tmp_path: Path) -> None:
    """Calling initialize_schema twice is safe and creates all v2 tables."""
    db_path = tmp_path / "nested" / "labbuddy.db"
    connection = open_connection(db_path)
    try:
        initialize_schema(connection)
        initialize_schema(connection)

        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table';"
        ).fetchall()
        table_names = {row["name"] for row in rows}
        assert EXPECTED_TABLES.issubset(table_names)

        version = connection.execute("PRAGMA user_version;").fetchone()[0]
        assert version == 6

        fk_enabled = connection.execute("PRAGMA foreign_keys;").fetchone()[0]
        assert fk_enabled == 1
    finally:
        connection.close()
