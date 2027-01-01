"""Versioned SQLite schema migrations, registry seeding, and v1->v2 table rebuilds."""

import datetime
import json
import sqlite3
from pathlib import Path
from typing import Any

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
    CREATE_RESULT_REVIEW_EVENTS_INDEXES,
    CREATE_RESULT_REVIEW_EVENTS_TABLE,
    CREATE_RESULT_REVIEW_EVENTS_TRIGGERS,
    CREATE_RESULTS_IMMUTABILITY_TRIGGER,
    CREATE_RESULTS_INDEXES,
    CREATE_RESULTS_TABLE,
    CREATE_TEST_PROFILES_OWNERSHIP_TRIGGERS,
    CREATE_TEST_PROFILES_TABLE,
    CREATE_UNIT_CONVERSIONS_INDEX,
    CREATE_UNIT_CONVERSIONS_TABLE,
    CREATE_USER_MUTATION_GATES_TABLE,
    CREATE_USER_MUTATION_PERMITS_INDEX,
    CREATE_USER_MUTATION_PERMITS_TABLE,
    CREATE_USER_RESET_OPERATIONS_INDEXES,
    CREATE_USER_RESET_OPERATIONS_TABLE,
    CREATE_USER_SESSIONS_INDEX,
    CREATE_USER_SESSIONS_TABLE,
    CREATE_USERS_TABLE,
    SCHEMA_VERSION,
    V8_DDL_STATEMENTS,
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


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?;",
        (table_name,),
    ).fetchone()
    return row is not None


def _column_names(connection: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        row["name"]
        for row in connection.execute(f"PRAGMA table_info({table_name});").fetchall()
    }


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
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(parameter_id, unit_normalized_key) DO NOTHING;
                """,
                (
                    entry.parameter_id,
                    unit_alias.text,
                    norm_unit,
                    unit_alias.factor,
                    unit_alias.offset_value,
                ),
            )

    return inserted_or_verified


def _ensure_legacy_users_in_tx(connection: sqlite3.Connection) -> None:
    """Verify all referenced user_ids exist in users; seed legacy placeholders if needed."""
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


def _collect_distinct_legacy_ids(
    connection: sqlite3.Connection,
) -> tuple[set[str], set[str], set[str]]:
    """Collect distinct non-null legacy IDs from results, test_profiles, and change_log."""
    res_col = (
        "test_id" if "test_id" in _column_names(connection, "results") else "parameter_id"
    )
    prof_col = (
        "test_id"
        if "test_id" in _column_names(connection, "test_profiles")
        else "parameter_id"
    )
    cl_col = (
        "test_id"
        if "test_id" in _column_names(connection, "change_log")
        else "parameter_id"
    )

    res_ids = {
        r[0]
        for r in connection.execute(
            f"SELECT DISTINCT {res_col} FROM results WHERE {res_col} IS NOT NULL;"
        ).fetchall()
    }
    prof_ids = {
        r[0]
        for r in connection.execute(
            f"SELECT DISTINCT {prof_col} FROM test_profiles WHERE {prof_col} IS NOT NULL;"
        ).fetchall()
    }
    cl_ids = {
        r[0]
        for r in connection.execute(
            f"SELECT DISTINCT {cl_col} FROM change_log WHERE {cl_col} IS NOT NULL;"
        ).fetchall()
    }
    return res_ids, prof_ids, cl_ids


def _build_legacy_mappings_in_tx(
    connection: sqlite3.Connection,
) -> tuple[dict[str, str], list[str]]:
    """Map distinct legacy IDs from results, test_profiles, and change_log against registry."""
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    registry_ids = {
        row["parameter_id"]
        for row in connection.execute(
            "SELECT parameter_id FROM parameter_registry;"
        ).fetchall()
    }

    res_ids, prof_ids, cl_ids = _collect_distinct_legacy_ids(connection)
    all_legacy_ids = sorted(res_ids | prof_ids | cl_ids)

    mapping: dict[str, str] = {}
    unmapped: list[str] = []

    for legacy_id in all_legacy_ids:
        sources: list[str] = []
        if legacy_id in res_ids:
            sources.append("results")
        if legacy_id in prof_ids:
            sources.append("test_profiles")
        if legacy_id in cl_ids:
            sources.append("change_log")
        source_label = "+".join(sources)

        if legacy_id in registry_ids:
            mapping[legacy_id] = legacy_id
            connection.execute(
                """
                INSERT INTO legacy_parameter_mapping (
                    legacy_test_id, canonical_parameter_id, mapping_status,
                    mapping_source, review_metadata_json, migrated_at
                ) VALUES (?, ?, 'mapped', ?, ?, ?);
                """,
                (
                    legacy_id,
                    legacy_id,
                    source_label,
                    json.dumps({"sources": sources}),
                    now_iso,
                ),
            )
        else:
            unmapped.append(legacy_id)
            connection.execute(
                """
                INSERT INTO legacy_parameter_mapping (
                    legacy_test_id, canonical_parameter_id, mapping_status,
                    mapping_source, review_metadata_json, migrated_at
                ) VALUES (?, NULL, 'unmapped', ?, ?, ?);
                """,
                (
                    legacy_id,
                    source_label,
                    json.dumps(
                        {
                            "reason": "missing_in_parameter_registry",
                            "sources": sources,
                        }
                    ),
                    now_iso,
                ),
            )

    # Longitudinal profiles and change_log entries require a valid canonical parameter_id.
    # Never silently skip or drop them: abort migration if any are unresolved.
    unresolved_longitudinal = sorted((prof_ids | cl_ids) - set(mapping.keys()))
    if unresolved_longitudinal:
        raise RuntimeError(
            "Cannot migrate longitudinal history: unresolved parameter ID(s) in "
            f"test_profiles/change_log: {', '.join(unresolved_longitudinal)}"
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

    id_col = (
        "test_id"
        if "test_id" in _column_names(connection, "results_v1_old")
        else "parameter_id"
    )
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


def _derive_migrated_report_statuses_in_tx(connection: sqlite3.Connection) -> None:
    """Derive reports.processing_status after results are rebuilt."""
    connection.execute(
        """
        UPDATE reports
        SET processing_status = CASE
            WHEN EXISTS (
                SELECT 1 FROM results rs
                WHERE rs.report_id = reports.id AND rs.parse_status = 'NEEDS_REVIEW'
            ) THEN 'needs_review'
            WHEN NOT EXISTS (
                SELECT 1 FROM results rs WHERE rs.report_id = reports.id
            ) THEN 'needs_review'
            ELSE 'processed'
        END;
        """
    )


def _rebuild_test_profiles_in_tx(
    connection: sqlite3.Connection, mapping: dict[str, str]
) -> None:
    connection.execute("ALTER TABLE test_profiles RENAME TO test_profiles_v1_old;")
    connection.execute(CREATE_TEST_PROFILES_TABLE)

    id_col = (
        "test_id"
        if "test_id" in _column_names(connection, "test_profiles_v1_old")
        else "parameter_id"
    )
    rows = connection.execute("SELECT * FROM test_profiles_v1_old;").fetchall()
    for row in rows:
        legacy_tid = row[id_col]
        mapped_pid = mapping.get(legacy_tid) if legacy_tid is not None else None
        if mapped_pid is None:
            raise RuntimeError(
                f"Unresolved test_profiles parameter_id '{legacy_tid}' for user '{row['user_id']}'."
            )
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

    id_col = (
        "test_id"
        if "test_id" in _column_names(connection, "change_log_v1_old")
        else "parameter_id"
    )
    rows = connection.execute(
        """
        SELECT cl.*,
               rp.user_id AS owner_user_id,
               prev.user_id AS prev_owner_user_id
        FROM change_log_v1_old cl
        LEFT JOIN reports rp ON rp.id = cl.report_id
        LEFT JOIN reports prev ON prev.id = cl.previous_report_id
        ORDER BY cl.id ASC;
        """
    ).fetchall()
    for row in rows:
        if row["owner_user_id"] is None:
            raise RuntimeError(
                f"Orphaned change_log id={row['id']} references missing report_id={row['report_id']}."
            )
        if row["previous_report_id"] is not None:
            if row["prev_owner_user_id"] is None:
                raise RuntimeError(
                    f"Orphaned change_log id={row['id']} references missing previous_report_id={row['previous_report_id']}."
                )
            if row["prev_owner_user_id"] != row["owner_user_id"]:
                raise RuntimeError(
                    f"Cross-user ownership mismatch in change_log id={row['id']}: "
                    f"report {row['report_id']} ({row['owner_user_id']}) vs "
                    f"previous_report {row['previous_report_id']} ({row['prev_owner_user_id']})."
                )

        legacy_tid = row[id_col]
        mapped_pid = mapping.get(legacy_tid) if legacy_tid is not None else None
        if mapped_pid is None:
            raise RuntimeError(
                f"Unresolved change_log parameter_id '{legacy_tid}' on row id={row['id']}."
            )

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


def _capture_v1_snapshot(connection: sqlite3.Connection) -> dict[str, Any]:
    """Capture full pre-migration records for strict post-migration reconciliation."""
    prof_col = (
        "test_id"
        if "test_id" in _column_names(connection, "test_profiles")
        else "parameter_id"
    )
    cl_col = (
        "test_id"
        if "test_id" in _column_names(connection, "change_log")
        else "parameter_id"
    )
    return {
        "counts": {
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
                "analysis_notes",
                "report_explanations",
            )
        },
        "reports": [
            (r["id"], r["user_id"], r["file_hash"], r["report_date"])
            for r in connection.execute(
                "SELECT id, user_id, file_hash, report_date FROM reports ORDER BY id;"
            ).fetchall()
        ],
        "results": [
            (
                r["id"],
                r["report_id"],
                r["original_name"],
                r["value"],
                r["value_text"],
                r["unit"],
                r["ref_original_text"],
                r["status"],
                r["source_raw_text"],
            )
            for r in connection.execute(
                "SELECT id, report_id, original_name, value, value_text, unit, "
                "ref_original_text, status, source_raw_text FROM results ORDER BY id;"
            ).fetchall()
        ],
        "profiles": [
            (
                r["user_id"],
                r[prof_col],
                r["times_seen"],
                r["times_abnormal"],
                r["baseline_value_canonical"],
                r["current_status"],
                r["streak_length"],
                r["first_abnormal_date"],
                r["last_abnormal_date"],
                r["watch_state"],
                r["last_report_id"],
                r["updated_at"],
            )
            for r in connection.execute(
                f"SELECT user_id, {prof_col}, times_seen, times_abnormal, "
                "baseline_value_canonical, current_status, streak_length, "
                "first_abnormal_date, last_abnormal_date, "
                "watch_state, last_report_id, updated_at FROM test_profiles "
                f"ORDER BY user_id, {prof_col};"
            ).fetchall()
        ],
        "change_log": [
            (
                r["id"],
                r["report_id"],
                r["previous_report_id"],
                r[cl_col],
                r["label"],
                r["previous_status"],
                r["current_status"],
                r["previous_value_canonical"],
                r["current_value_canonical"],
                r["absolute_change"],
                r["percent_change"],
                r["range_differs"],
            )
            for r in connection.execute(
                f"SELECT id, report_id, previous_report_id, {cl_col}, label, "
                "previous_status, current_status, previous_value_canonical, "
                "current_value_canonical, absolute_change, percent_change, range_differs "
                "FROM change_log ORDER BY id;"
            ).fetchall()
        ],
    }


def _reconcile_post_migration(
    connection: sqlite3.Connection,
    baseline: dict[str, Any],
    mapping: dict[str, str],
) -> dict[str, int]:
    """Reconcile every migrated table, record, FK, and ownership invariant before commit."""
    fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
    if fk_violations:
        raise RuntimeError(
            f"Foreign key check failed during v1->v2 migration: {len(fk_violations)} violation(s)."
        )

    post_counts: dict[str, int] = {}
    for t, expected in baseline["counts"].items():
        if t == "users":
            # _ensure_legacy_users_in_tx may insert missing legacy users.
            actual = connection.execute("SELECT COUNT(*) FROM users;").fetchone()[0]
            if actual < expected:
                raise RuntimeError(f"User count shrank: {actual} < {expected}.")
            post_counts[t] = actual
            continue
        actual = connection.execute(f"SELECT COUNT(*) FROM {t};").fetchone()[0]
        if actual != expected:
            raise RuntimeError(
                f"Row count mismatch on {t}: expected {expected}, got {actual}."
            )
        post_counts[t] = actual

    post_reports = [
        (r["id"], r["user_id"], r["file_hash"], r["report_date"])
        for r in connection.execute(
            "SELECT id, user_id, file_hash, report_date FROM reports ORDER BY id;"
        ).fetchall()
    ]
    if post_reports != baseline["reports"]:
        raise RuntimeError("Report record reconciliation mismatch.")

    post_results = [
        (
            r["id"],
            r["report_id"],
            r["original_name"],
            r["value"],
            r["value_text"],
            r["unit"],
            r["ref_original_text"],
            r["status"],
            r["source_raw_text"],
        )
        for r in connection.execute(
            "SELECT id, report_id, original_name, value, value_text, unit, "
            "ref_original_text, status, source_raw_text FROM results ORDER BY id;"
        ).fetchall()
    ]
    if post_results != baseline["results"]:
        raise RuntimeError("Result raw-record reconciliation mismatch.")

    expected_profiles = sorted(
        (
            r[0],
            mapping[r[1]],
            r[2],
            r[3],
            r[4],
            r[5],
            r[6],
            r[7],
            r[8],
            r[9],
            r[10],
            r[11],
        )
        for r in baseline["profiles"]
    )
    post_profiles = [
        (
            r["user_id"],
            r["parameter_id"],
            r["times_seen"],
            r["times_abnormal"],
            r["baseline_value_canonical"],
            r["current_status"],
            r["streak_length"],
            r["first_abnormal_date"],
            r["last_abnormal_date"],
            r["watch_state"],
            r["last_report_id"],
            r["updated_at"],
        )
        for r in connection.execute(
            "SELECT user_id, parameter_id, times_seen, times_abnormal, "
            "baseline_value_canonical, current_status, streak_length, "
            "first_abnormal_date, last_abnormal_date, "
            "watch_state, last_report_id, updated_at FROM test_profiles "
            "ORDER BY user_id, parameter_id;"
        ).fetchall()
    ]
    if post_profiles != expected_profiles:
        raise RuntimeError("Test profile record reconciliation mismatch.")

    expected_cl = [
        (
            r[0],
            r[1],
            r[2],
            mapping[r[3]],
            r[4],
            r[5],
            r[6],
            r[7],
            r[8],
            r[9],
            r[10],
            r[11],
        )
        for r in baseline["change_log"]
    ]
    post_cl = [
        (
            r["id"],
            r["report_id"],
            r["previous_report_id"],
            r["parameter_id"],
            r["label"],
            r["previous_status"],
            r["current_status"],
            r["previous_value_canonical"],
            r["current_value_canonical"],
            r["absolute_change"],
            r["percent_change"],
            r["range_differs"],
        )
        for r in connection.execute(
            "SELECT id, report_id, previous_report_id, parameter_id, label, "
            "previous_status, current_status, previous_value_canonical, "
            "current_value_canonical, absolute_change, percent_change, range_differs "
            "FROM change_log ORDER BY id;"
        ).fetchall()
    ]
    if post_cl != expected_cl:
        raise RuntimeError("Change-log record reconciliation mismatch.")

    return post_counts


def _migrate_v1_to_v2(
    db_path: Path, catalog: list[CatalogEntry] | None = None
) -> MigrationReport:
    """Atomically migrate a v1 SQLite database to v2 via table rebuilds."""
    connection = open_connection(db_path)
    try:
        baseline = _capture_v1_snapshot(connection)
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
            _derive_migrated_report_statuses_in_tx(connection)
            _rebuild_test_profiles_in_tx(connection, mapping)
            _rebuild_change_log_in_tx(connection, mapping)
            _rebuild_analysis_notes_in_tx(connection)
            _rebuild_report_explanations_in_tx(connection)

            post_counts = _reconcile_post_migration(connection, baseline, mapping)
            connection.execute("PRAGMA user_version = 2;")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        connection.execute("PRAGMA foreign_keys = ON;")
        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=1,
            to_version=2,
            seeded_parameters=seeded_count,
            mapped_legacy_ids=len(mapping),
            unmapped_legacy_ids=unmapped,
            preserved_counts=post_counts,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def _migrate_v2_to_v3(db_path: Path) -> MigrationReport:
    """Additively migrate a v2 SQLite database to v3 (result_review_events)."""
    connection = open_connection(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE;")
        try:
            connection.execute(CREATE_RESULT_REVIEW_EVENTS_TABLE)
            for idx_sql in CREATE_RESULT_REVIEW_EVENTS_INDEXES:
                connection.execute(idx_sql)
            for trg_sql in CREATE_RESULT_REVIEW_EVENTS_TRIGGERS:
                connection.execute(trg_sql)

            fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during v2->v3 migration: {len(fk_violations)} violation(s)."
                )

            connection.execute("PRAGMA user_version = 3;")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=2,
            to_version=3,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def _migrate_v3_to_v4(db_path: Path) -> MigrationReport:
    """Additively migrate a v3 SQLite database to v4 (user_reset_operations)."""
    connection = open_connection(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE;")
        try:
            connection.execute(CREATE_USER_RESET_OPERATIONS_TABLE)
            for idx_sql in CREATE_USER_RESET_OPERATIONS_INDEXES:
                connection.execute(idx_sql)

            fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during v3->v4 migration: {len(fk_violations)} violation(s)."
                )

            connection.execute("PRAGMA user_version = 4;")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=3,
            to_version=4,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def _migrate_v4_to_v5(db_path: Path) -> MigrationReport:
    """Additively migrate a v4 DB to v5 (reset worker leases, mutation gates, and permits)."""
    connection = open_connection(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE;")
        try:
            cols = _column_names(connection, "user_reset_operations")
            if "worker_id" not in cols:
                connection.execute(
                    "ALTER TABLE user_reset_operations ADD COLUMN worker_id TEXT;"
                )
            if "lease_expires_at" not in cols:
                connection.execute(
                    "ALTER TABLE user_reset_operations ADD COLUMN lease_expires_at TEXT;"
                )
            connection.execute(CREATE_USER_MUTATION_GATES_TABLE)
            connection.execute(CREATE_USER_MUTATION_PERMITS_TABLE)
            connection.execute(CREATE_USER_MUTATION_PERMITS_INDEX)

            fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during v4->v5 migration: {len(fk_violations)} violation(s)."
                )

            connection.execute("PRAGMA user_version = 5;")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=4,
            to_version=5,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def _migrate_v5_to_v6(db_path: Path) -> MigrationReport:
    """Additively migrate a v5 DB to v6 (monotonically increasing claim_generation)."""
    connection = open_connection(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE;")
        try:
            cols = _column_names(connection, "user_reset_operations")
            if "claim_generation" not in cols:
                connection.execute(
                    "ALTER TABLE user_reset_operations "
                    "ADD COLUMN claim_generation INTEGER NOT NULL DEFAULT 0 "
                    "CHECK (claim_generation >= 0);"
                )

            fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during v5->v6 migration: {len(fk_violations)} violation(s)."
                )

            connection.execute("PRAGMA user_version = 6;")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=5,
            to_version=6,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def _migrate_v6_to_v7(db_path: Path) -> MigrationReport:
    """Additively migrate a v6 DB to v7 (two-phase ownership handoff & completion tokens)."""
    connection = open_connection(db_path)
    try:
        connection.execute("BEGIN IMMEDIATE;")
        try:
            cols = _column_names(connection, "user_reset_operations")
            if "ownership_state" not in cols:
                connection.execute(
                    "ALTER TABLE user_reset_operations "
                    "ADD COLUMN ownership_state TEXT NOT NULL DEFAULT 'UNCLAIMED' "
                    "CHECK (ownership_state IN ('UNCLAIMED', 'TAKEOVER_PENDING', 'ACTIVE', 'COMPLETED'));"
                )
            if "pending_worker_id" not in cols:
                connection.execute(
                    "ALTER TABLE user_reset_operations ADD COLUMN pending_worker_id TEXT;"
                )
            if "pending_claim_generation" not in cols:
                connection.execute(
                    "ALTER TABLE user_reset_operations ADD COLUMN pending_claim_generation INTEGER;"
                )
            if "completion_token" not in cols:
                connection.execute(
                    "ALTER TABLE user_reset_operations ADD COLUMN completion_token TEXT;"
                )
            connection.execute(
                """
                UPDATE user_reset_operations
                SET ownership_state = CASE
                    WHEN status = 'COMPLETED' THEN 'COMPLETED'
                    WHEN worker_id IS NOT NULL THEN 'ACTIVE'
                    ELSE 'UNCLAIMED'
                END;
                """
            )

            fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during v6->v7 migration: {len(fk_violations)} violation(s)."
                )

            connection.execute("PRAGMA user_version = 7;")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=6,
            to_version=7,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def _migrate_v7_to_v8(db_path: Path) -> MigrationReport:
    """Migrate a v7 DB to v8 (FINALIZATION_PENDING state and activation_token)."""
    connection = open_connection(db_path)
    try:
        connection.execute("PRAGMA foreign_keys = OFF;")
        connection.execute("BEGIN IMMEDIATE;")
        try:
            connection.execute(
                """
                CREATE TABLE user_reset_operations_v8 (
                    operation_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
                    idempotency_key TEXT NOT NULL,
                    status TEXT NOT NULL
                        CHECK (status IN (
                            'REQUESTED',
                            'CHAT_DELETE_PENDING',
                            'CLINICAL_DELETE_PENDING',
                            'FINALIZATION_PENDING',
                            'RECOVERY_REQUIRED',
                            'COMPLETED'
                        )),
                    phase TEXT NOT NULL
                        CHECK (phase IN (
                            'REQUESTED',
                            'CHAT_DELETE',
                            'CLINICAL_DELETE',
                            'FINALIZATION',
                            'COMPLETED'
                        )),
                    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                    last_failure_code TEXT,
                    worker_id TEXT,
                    lease_expires_at TEXT,
                    claim_generation INTEGER NOT NULL DEFAULT 0 CHECK (claim_generation >= 0),
                    ownership_state TEXT NOT NULL DEFAULT 'UNCLAIMED'
                        CHECK (ownership_state IN ('UNCLAIMED', 'TAKEOVER_PENDING', 'ACTIVE', 'COMPLETED')),
                    pending_worker_id TEXT,
                    pending_claim_generation INTEGER,
                    activation_token TEXT,
                    completion_token TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    completed_at TEXT,
                    CHECK (
                        (status = 'COMPLETED' AND phase = 'COMPLETED' AND completed_at IS NOT NULL)
                        OR (status != 'COMPLETED' AND completed_at IS NULL)
                    ),
                    UNIQUE (user_id, idempotency_key)
                );
                """
            )
            cols = _column_names(connection, "user_reset_operations")
            act_expr = "activation_token" if "activation_token" in cols else "NULL"
            connection.execute(
                f"""
                INSERT INTO user_reset_operations_v8 (
                    operation_id, user_id, idempotency_key, status, phase, attempt_count,
                    last_failure_code, worker_id, lease_expires_at, claim_generation,
                    ownership_state, pending_worker_id, pending_claim_generation,
                    activation_token, completion_token, created_at, updated_at, completed_at
                )
                SELECT
                    operation_id, user_id, idempotency_key, status, phase, attempt_count,
                    last_failure_code, worker_id, lease_expires_at, claim_generation,
                    ownership_state, pending_worker_id, pending_claim_generation,
                    {act_expr}, completion_token, created_at, updated_at, completed_at
                FROM user_reset_operations;
                """
            )
            connection.execute("DROP TABLE user_reset_operations;")
            connection.execute(
                "ALTER TABLE user_reset_operations_v8 RENAME TO user_reset_operations;"
            )
            for idx_sql in CREATE_USER_RESET_OPERATIONS_INDEXES:
                connection.execute(idx_sql)

            connection.execute("PRAGMA foreign_keys = ON;")
            fk_violations = connection.execute("PRAGMA foreign_key_check;").fetchall()
            if fk_violations:
                raise RuntimeError(
                    f"Foreign key check failed during v7->v8 migration: {len(fk_violations)} violation(s)."
                )

            connection.execute("PRAGMA user_version = 8;")
            connection.commit()
        except Exception:
            connection.rollback()
            raise

        wal_mode = enable_wal_mode(connection)
        return MigrationReport(
            from_version=7,
            to_version=8,
            wal_mode=wal_mode,
        )
    finally:
        connection.close()


def ensure_schema_and_migrate(
    db_path: Path, catalog: list[CatalogEntry] | None = None
) -> MigrationReport:
    """Initialize a fresh DB at v8, migrate v1..v7->v8, or verify v8."""
    connection = open_connection(db_path)
    try:
        current_version = int(
            connection.execute("PRAGMA user_version;").fetchone()[0]
        )
        if current_version == 0:
            connection.execute("BEGIN IMMEDIATE;")
            try:
                for stmt in V8_DDL_STATEMENTS:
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
        v2_rep = _migrate_v1_to_v2(db_path, catalog=catalog)
        _migrate_v2_to_v3(db_path)
        _migrate_v3_to_v4(db_path)
        _migrate_v4_to_v5(db_path)
        _migrate_v5_to_v6(db_path)
        _migrate_v6_to_v7(db_path)
        v8_rep = _migrate_v7_to_v8(db_path)
        return MigrationReport(
            from_version=1,
            to_version=v8_rep.to_version,
            seeded_parameters=v2_rep.seeded_parameters,
            mapped_legacy_ids=v2_rep.mapped_legacy_ids,
            unmapped_legacy_ids=v2_rep.unmapped_legacy_ids,
            preserved_counts=v2_rep.preserved_counts,
            wal_mode=v8_rep.wal_mode,
        )

    if current_version == 2:
        _migrate_v2_to_v3(db_path)
        _migrate_v3_to_v4(db_path)
        _migrate_v4_to_v5(db_path)
        _migrate_v5_to_v6(db_path)
        _migrate_v6_to_v7(db_path)
        v8_rep = _migrate_v7_to_v8(db_path)
        return MigrationReport(
            from_version=2,
            to_version=v8_rep.to_version,
            wal_mode=v8_rep.wal_mode,
        )

    if current_version == 3:
        _migrate_v3_to_v4(db_path)
        _migrate_v4_to_v5(db_path)
        _migrate_v5_to_v6(db_path)
        _migrate_v6_to_v7(db_path)
        v8_rep = _migrate_v7_to_v8(db_path)
        return MigrationReport(
            from_version=3,
            to_version=v8_rep.to_version,
            wal_mode=v8_rep.wal_mode,
        )

    if current_version == 4:
        _migrate_v4_to_v5(db_path)
        _migrate_v5_to_v6(db_path)
        _migrate_v6_to_v7(db_path)
        v8_rep = _migrate_v7_to_v8(db_path)
        return MigrationReport(
            from_version=4,
            to_version=v8_rep.to_version,
            wal_mode=v8_rep.wal_mode,
        )

    if current_version == 5:
        _migrate_v5_to_v6(db_path)
        _migrate_v6_to_v7(db_path)
        v8_rep = _migrate_v7_to_v8(db_path)
        return MigrationReport(
            from_version=5,
            to_version=v8_rep.to_version,
            wal_mode=v8_rep.wal_mode,
        )

    if current_version == 6:
        _migrate_v6_to_v7(db_path)
        v8_rep = _migrate_v7_to_v8(db_path)
        return MigrationReport(
            from_version=6,
            to_version=v8_rep.to_version,
            wal_mode=v8_rep.wal_mode,
        )

    if current_version == 7:
        return _migrate_v7_to_v8(db_path)

    raise RuntimeError(f"Unsupported schema version {current_version}.")
