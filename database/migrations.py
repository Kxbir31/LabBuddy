"""Versioned SQLite schema migrations, registry seeding, and v1->v2 table rebuilds."""

import datetime
import json
import sqlite3
from pathlib import Path

from pydantic import BaseModel

from database.connection import enable_wal_mode, open_connection
from database.schema import (
    CREATE_ANALYSIS_NOTES_TABLE,
    CREATE_CHANGE_LOG_INDEX,
    CREATE_CHANGE_LOG_TABLE,
    CREATE_LEGACY_PARAMETER_MAPPING_TABLE,
    CREATE_PARAMETER_ALIASES_INDEX,
    CREATE_PARAMETER_ALIASES_TABLE,
    CREATE_PARAMETER_REGISTRY_TABLE,
    CREATE_REPORT_EXPLANATIONS_INDEX,
    CREATE_REPORT_EXPLANATIONS_TABLE,
    CREATE_REPORTS_TABLE,
    CREATE_RESULTS_IMMUTABILITY_TRIGGER,
    CREATE_RESULTS_INDEXES,
    CREATE_RESULTS_TABLE,
    CREATE_TEST_PROFILES_OWNERSHIP_TRIGGERS,
    CREATE_TEST_PROFILES_TABLE,
    CREATE_UNIT_CONVERSIONS_INDEX,
    CREATE_UNIT_CONVERSIONS_TABLE,
    SCHEMA_VERSION,
    initialize_schema,
)
from services.result_schemas import REASON_UNMAPPED_TEST_NAME
from services.test_catalog import (
    DEFAULT_CATALOG_PATH,
    CatalogEntry,
    load_catalog,
    normalize_test_name,
    normalize_unit_key,
)


class MigrationReport(BaseModel):
    """Summary of schema initialization or v1->v2 migration execution."""

    from_version: int
    to_version: int
    seeded_parameters: int = 0
    mapped_legacy_ids: int = 0
    unmapped_legacy_ids: list[str] = []
    preserved_counts: dict[str, int] = {}
    wal_mode: str = ""


def seed_parameter_registry_in_tx(
    connection: sqlite3.Connection,
    catalog: list[CatalogEntry] | None = None,
    registry_version: str = "1.0",
) -> int:
    """Idempotently seed parameter_registry, parameter_aliases, and unit_conversions.

    Does not overwrite manually reviewed registry fields (e.g. is_active=0).
    Must be called inside an active transaction.
    """
    entries = catalog if catalog is not None else load_catalog(DEFAULT_CATALOG_PATH)
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    inserted_or_verified = 0

    for entry in entries:
        connection.execute(
            """
            INSERT INTO parameter_registry (
                parameter_id, canonical_name, display_name, category,
                canonical_unit, plausible_min, plausible_max, is_active,
                registry_version, parameter_metadata_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, '{}', ?, ?)
            ON CONFLICT(parameter_id) DO NOTHING;
            """,
            (
                entry.parameter_id,
                entry.canonical_name,
                entry.canonical_name,
                entry.category,
                entry.canonical_unit,
                entry.plausible_min,
                entry.plausible_max,
                registry_version,
                now_iso,
                now_iso,
            ),
        )
        inserted_or_verified += 1

        for alias in entry.aliases:
            norm_alias = normalize_test_name(alias)
            if not norm_alias:
                continue
            connection.execute(
                """
                INSERT INTO parameter_aliases (parameter_id, alias_raw, alias_normalized)
                VALUES (?, ?, ?)
                ON CONFLICT(parameter_id, alias_normalized) DO NOTHING;
                """,
                (entry.parameter_id, alias, norm_alias),
            )

        for unit_alias in entry.unit_aliases:
            norm_unit = normalize_unit_key(unit_alias.text)
            if not norm_unit:
                continue
            connection.execute(
                """
                INSERT INTO unit_conversions (
                    parameter_id, unit_raw, unit_normalized_key, scale_factor, offset_value
                ) VALUES (?, ?, ?, ?, 0.0)
                ON CONFLICT(parameter_id, unit_normalized_key) DO NOTHING;
                """,
                (entry.parameter_id, unit_alias.text, norm_unit, unit_alias.factor),
            )

    return inserted_or_verified


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;",
        (table_name,),
    ).fetchone()
    return row is not None


def _ensure_legacy_users_in_tx(connection: sqlite3.Connection) -> None:
    """Verify all referenced user_ids exist in users; seed default_user if needed."""
    from database.schema import CREATE_USER_SESSIONS_INDEX, CREATE_USER_SESSIONS_TABLE, CREATE_USERS_TABLE

    if not _table_exists(connection, "users"):
        connection.execute(CREATE_USERS_TABLE)
    if not _table_exists(connection, "user_sessions"):
        connection.execute(CREATE_USER_SESSIONS_TABLE)
        connection.execute(CREATE_USER_SESSIONS_INDEX)

    unions = [
        "SELECT user_id FROM reports",
        "SELECT user_id FROM test_profiles",
    ]
    if _table_exists(connection, "report_explanations"):
        unions.append("SELECT user_id FROM report_explanations")
    union_sql = " UNION ".join(unions)
    orphan_rows = connection.execute(
        f"SELECT DISTINCT user_id FROM ({union_sql}) WHERE user_id NOT IN (SELECT id FROM users);"
    ).fetchall()
    orphan_ids = {row["user_id"] for row in orphan_rows}
    if not orphan_ids:
        return

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    for uid in sorted(orphan_ids):
        connection.execute(
            """
            INSERT INTO users (id, email, full_name, password_hash, is_active, created_at)
            VALUES (?, ?, ?, 'legacy-migrated-no-login', 1, ?)
            ON CONFLICT(id) DO NOTHING;
            """,
            (uid, f"{uid}@legacy.local", uid, now_iso),
        )


def _column_names(connection: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        row["name"]
        for row in connection.execute(f"PRAGMA table_info({table_name});").fetchall()
    }


def _build_legacy_mappings_in_tx(
    connection: sqlite3.Connection,
) -> tuple[dict[str, str], list[str]]:
    """Map distinct legacy results.test_id values against parameter_registry."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    registry_ids = {
        row["parameter_id"]
        for row in connection.execute(
            "SELECT parameter_id FROM parameter_registry;"
        ).fetchall()
    }
    id_col = "test_id" if "test_id" in _column_names(connection, "results") else "parameter_id"
    legacy_rows = connection.execute(
        f"SELECT DISTINCT {id_col} AS legacy_id FROM results WHERE {id_col} IS NOT NULL ORDER BY {id_col};"
    ).fetchall()

    mapping: dict[str, str] = {}
    unmapped: list[str] = []

    for row in legacy_rows:
        legacy_id = row["legacy_id"]
        if legacy_id in registry_ids:
            mapping[legacy_id] = legacy_id
            connection.execute(
                """
                INSERT INTO legacy_parameter_mapping (
                    legacy_test_id, canonical_parameter_id, mapping_status,
                    mapping_source, review_metadata_json, migrated_at
                ) VALUES (?, ?, 'mapped', 'exact_id_match', '{}', ?);
                """,
                (legacy_id, legacy_id, now_iso),
            )
        else:
            unmapped.append(legacy_id)
            connection.execute(
                """
                INSERT INTO legacy_parameter_mapping (
                    legacy_test_id, canonical_parameter_id, mapping_status,
                    mapping_source, review_metadata_json, migrated_at
                ) VALUES (?, NULL, 'unmapped', 'v1_migration', ?, ?);
                """,
                (
                    legacy_id,
                    json.dumps({"reason": "missing_in_parameter_registry"}),
                    now_iso,
                ),
            )

    return mapping, unmapped


def _rebuild_reports_in_tx(connection: sqlite3.Connection) -> None:
    connection.execute("ALTER TABLE reports RENAME TO reports_v1_old;")
    connection.execute(CREATE_REPORTS_TABLE)
    connection.execute(
        """
        INSERT INTO reports (
            id, user_id, file_hash, file_name, report_date, date_source,
            date_label, lab_name, page_count, uploaded_at,
            processing_status, extraction_metadata_json, is_excluded
        )
        SELECT
            id, user_id, file_hash, file_name, report_date, date_source,
            date_label, lab_name, page_count, uploaded_at,
            'processed', '{}', is_excluded
        FROM reports_v1_old;
        """
    )
    connection.execute("DROP TABLE reports_v1_old;")


def _rebuild_results_in_tx(
    connection: sqlite3.Connection, mapping: dict[str, str]
) -> None:
    connection.execute("DROP TRIGGER IF EXISTS prevent_immutable_result_updates;")
    connection.execute("ALTER TABLE results RENAME TO results_v1_old;")
    connection.execute(CREATE_RESULTS_TABLE)

    id_col = "test_id" if "test_id" in _column_names(connection, "results_v1_old") else "parameter_id"
    rows = connection.execute("SELECT * FROM results_v1_old ORDER BY id ASC;").fetchall()
    for row in rows:
        legacy_tid = row[id_col]
        mapped_pid = mapping.get(legacy_tid) if legacy_tid is not None else None
        parse_status = row["parse_status"]
        reasons = json.loads(row["review_reasons"])

        if mapped_pid is None:
            parse_status = "NEEDS_REVIEW"
            if REASON_UNMAPPED_TEST_NAME not in reasons:
                reasons.append(REASON_UNMAPPED_TEST_NAME)

        connection.execute(
            """
            INSERT INTO results (
                id, report_id, parameter_id, original_name, canonical_name,
                value, value_text, unit, unit_normalized, value_canonical,
                ref_original_text, ref_type, ref_low, ref_high,
                ref_low_inclusive, ref_high_inclusive,
                ref_low_canonical, ref_high_canonical,
                status, lab_flag, is_lab_critical, parse_status,
                review_reasons, extraction_confidence,
                source_page, source_position, source_method, source_raw_text
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?);
            """,
            (
                row["id"],
                row["report_id"],
                mapped_pid,
                row["original_name"],
                row["canonical_name"],
                row["value"],
                row["value_text"],
                row["unit"],
                row["unit_normalized"],
                row["value_canonical"],
                row["ref_original_text"],
                row["ref_type"],
                row["ref_low"],
                row["ref_high"],
                row["ref_low_inclusive"],
                row["ref_high_inclusive"],
                row["ref_low_canonical"],
                row["ref_high_canonical"],
                row["status"],
                row["lab_flag"],
                row["is_lab_critical"],
                parse_status,
                json.dumps(reasons),
                row["source_page"],
                row["source_position"],
                row["source_method"],
                row["source_raw_text"],
            ),
        )

    connection.execute("DROP TABLE results_v1_old;")
    for idx_sql in CREATE_RESULTS_INDEXES:
        connection.execute(idx_sql)
    connection.execute(CREATE_RESULTS_IMMUTABILITY_TRIGGER)


def _rebuild_test_profiles_in_tx(
    connection: sqlite3.Connection, mapping: dict[str, str]
) -> None:
    connection.execute("ALTER TABLE test_profiles RENAME TO test_profiles_v1_old;")
    connection.execute(CREATE_TEST_PROFILES_TABLE)

    id_col = "test_id" if "test_id" in _column_names(connection, "test_profiles_v1_old") else "parameter_id"
    rows = connection.execute("SELECT * FROM test_profiles_v1_old;").fetchall()
    for row in rows:
        mapped_pid = mapping.get(row[id_col])
        if mapped_pid is None:
            continue
        connection.execute(
            """
            INSERT INTO test_profiles (
                user_id, parameter_id, times_seen, times_abnormal,
                baseline_value_canonical, current_status, streak_length,
                first_abnormal_date, last_abnormal_date, last_report_id,
                watch_state, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                row["user_id"],
                mapped_pid,
                row["times_seen"],
                row["times_abnormal"],
                row["baseline_value_canonical"],
                row["current_status"],
                row["streak_length"],
                row["first_abnormal_date"],
                row["last_abnormal_date"],
                row["last_report_id"],
                row["watch_state"],
                row["updated_at"],
            ),
        )
    connection.execute("DROP TABLE test_profiles_v1_old;")
    for trg_sql in CREATE_TEST_PROFILES_OWNERSHIP_TRIGGERS:
        connection.execute(trg_sql)


def _rebuild_change_log_in_tx(
    connection: sqlite3.Connection, mapping: dict[str, str]
) -> None:
    connection.execute("ALTER TABLE change_log RENAME TO change_log_v1_old;")
    connection.execute(CREATE_CHANGE_LOG_TABLE)

    id_col = "test_id" if "test_id" in _column_names(connection, "change_log_v1_old") else "parameter_id"
    rows = connection.execute(
        """
        SELECT cl.*, rp.user_id AS owner_user_id
        FROM change_log_v1_old cl
        JOIN reports rp ON rp.id = cl.report_id
        ORDER BY cl.id ASC;
        """
    ).fetchall()
    for row in rows:
        mapped_pid = mapping.get(row[id_col])
        if mapped_pid is None:
            continue
        connection.execute(
            """
            INSERT INTO change_log (
                id, user_id, report_id, previous_report_id, parameter_id,
                label, previous_status, current_status,
                previous_value_canonical, current_value_canonical,
                absolute_change, percent_change, range_differs, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                row["id"],
                row["owner_user_id"],
                row["report_id"],
                row["previous_report_id"],
                mapped_pid,
                row["label"],
                row["previous_status"],
                row["current_status"],
                row["previous_value_canonical"],
                row["current_value_canonical"],
                row["absolute_change"],
                row["percent_change"],
                row["range_differs"],
                row["created_at"],
            ),
        )
    connection.execute("DROP TABLE change_log_v1_old;")
    connection.execute(CREATE_CHANGE_LOG_INDEX)


def _rebuild_analysis_notes_in_tx(connection: sqlite3.Connection) -> None:
    if not _table_exists(connection, "analysis_notes"):
        connection.execute(CREATE_ANALYSIS_NOTES_TABLE)
        return
    connection.execute("ALTER TABLE analysis_notes RENAME TO analysis_notes_v1_old;")
    connection.execute(CREATE_ANALYSIS_NOTES_TABLE)
    connection.execute(
        """
        INSERT INTO analysis_notes (id, report_id, summary_text, model_name, created_at)
        SELECT id, report_id, summary_text, model_name, created_at
        FROM analysis_notes_v1_old;
        """
    )
    connection.execute("DROP TABLE analysis_notes_v1_old;")


def _rebuild_report_explanations_in_tx(connection: sqlite3.Connection) -> None:
    if not _table_exists(connection, "report_explanations"):
        connection.execute(CREATE_REPORT_EXPLANATIONS_TABLE)
        connection.execute(CREATE_REPORT_EXPLANATIONS_INDEX)
        return
    connection.execute(
        "ALTER TABLE report_explanations RENAME TO report_explanations_v1_old;"
    )
    connection.execute(CREATE_REPORT_EXPLANATIONS_TABLE)
    connection.execute(
        """
        INSERT INTO report_explanations (
            id, user_id, report_id, report_label, summary_text, source,
            retried, validation_status, warnings_json, findings_json,
            report_ids_json, context_fingerprint, model_name, schema_version, created_at
        )
        SELECT
            id, user_id, report_id, report_label, summary_text, source,
            retried, validation_status, warnings_json, findings_json,
            report_ids_json, context_fingerprint, model_name, schema_version, created_at
        FROM report_explanations_v1_old;
        """
    )
    connection.execute("DROP TABLE report_explanations_v1_old;")
    connection.execute(CREATE_REPORT_EXPLANATIONS_INDEX)


def _migrate_v1_to_v2(
    db_path: Path, catalog: list[CatalogEntry] | None = None
) -> MigrationReport:
    """Atomically migrate a v1 SQLite database to v2 via table rebuilds."""
    connection = open_connection(db_path)
    try:
        baseline_counts = {
            t: (
                connection.execute(f"SELECT COUNT(*) FROM {t};").fetchone()[0]
                if _table_exists(connection, t)
                else 0
            )
            for t in (
                "users",
                "user_sessions",
                "reports",
                "results",
                "test_profiles",
                "change_log",
                "report_explanations",
            )
        }
        # Must be set outside an active transaction before rebuilding parent tables.
        connection.execute("PRAGMA foreign_keys = OFF;")
        connection.execute("BEGIN IMMEDIATE;")
        try:
            for ddl in (
                CREATE_PARAMETER_REGISTRY_TABLE,
                CREATE_PARAMETER_ALIASES_TABLE,
                CREATE_PARAMETER_ALIASES_INDEX,
                CREATE_UNIT_CONVERSIONS_TABLE,
                CREATE_UNIT_CONVERSIONS_INDEX,
                CREATE_LEGACY_PARAMETER_MAPPING_TABLE,
            ):
                connection.execute(ddl)

            seeded_count = seed_parameter_registry_in_tx(connection, catalog=catalog)
            _ensure_legacy_users_in_tx(connection)
            mapping, unmapped = _build_legacy_mappings_in_tx(connection)

            _rebuild_reports_in_tx(connection)
            _rebuild_results_in_tx(connection, mapping)
            _rebuild_test_profiles_in_tx(connection, mapping)
            _rebuild_change_log_in_tx(connection, mapping)
            _rebuild_analysis_notes_in_tx(connection)
            _rebuild_report_explanations_in_tx(connection)

            fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during v1->v2 migration: {len(fk_violations)} violation(s)."
                )

            post_counts = {
                t: connection.execute(f"SELECT COUNT(*) FROM {t};").fetchone()[0]
                for t in (
                    "users",
                    "user_sessions",
                    "reports",
                    "results",
                    "report_explanations",
                )
            }
            for table_name, expected in post_counts.items():
                if expected != baseline_counts[table_name]:
                    raise RuntimeError(
                        f"Row count mismatch on {table_name}: expected {baseline_counts[table_name]}, got {expected}."
                    )

            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        connection.execute("PRAGMA foreign_keys = ON;")
        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=1,
            to_version=SCHEMA_VERSION,
            seeded_parameters=seeded_count,
            mapped_legacy_ids=len(mapping),
            unmapped_legacy_ids=unmapped,
            preserved_counts=post_counts,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def ensure_schema_and_migrate(
    db_path: Path, catalog: list[CatalogEntry] | None = None
) -> MigrationReport:
    """Initialize a fresh DB at v2, migrate v1->v2 atomically, or verify v2."""
    connection = open_connection(db_path)
    try:
        current_version = int(
            connection.execute("PRAGMA user_version;").fetchone()[0]
        )
        if current_version == 0:
            from database.schema import V2_DDL_STATEMENTS

            connection.execute("BEGIN IMMEDIATE;")
            try:
                for stmt in V2_DDL_STATEMENTS:
                    connection.execute(stmt)
                seeded = seed_parameter_registry_in_tx(connection, catalog=catalog)
                connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION};")
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            wal_mode = enable_wal_mode(connection)
            return MigrationReport(
                from_version=0,
                to_version=SCHEMA_VERSION,
                seeded_parameters=seeded,
                wal_mode=wal_mode,
            )

        if current_version == SCHEMA_VERSION:
            wal_mode = enable_wal_mode(connection)
            return MigrationReport(
                from_version=SCHEMA_VERSION,
                to_version=SCHEMA_VERSION,
                wal_mode=wal_mode,
            )

        if current_version > SCHEMA_VERSION:
            raise RuntimeError(
                f"Unsupported database schema version {current_version} (max {SCHEMA_VERSION})."
            )
    finally:
        connection.close()

    if current_version == 1:
        return _migrate_v1_to_v2(db_path, catalog=catalog)

    raise RuntimeError(f"Unsupported schema version {current_version}.")
