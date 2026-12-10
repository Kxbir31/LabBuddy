"""Day 2.1 regression tests for migration integrity, report status policy, and SQLite registry."""

import datetime
import json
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
from config.settings import Settings
from database.connection import open_connection
from database.migrations import (
    _migrate_v1_to_v2,
    ensure_schema_and_migrate,
    seed_parameter_registry_in_tx,
)
from database.models import DateSource, ParameterRegistryEntry
from database.repository import ReportRepository
from services.report_parser import parse_report
from services.result_schemas import ExtractionMethod, ParseStatus, RawResultCandidate, SourceInfo
from services.result_validator import build_parsed_result
from services.schemas import IngestedReport, LabeledDate, ReportMetadata


def _create_synthetic_v1_db(db_path: Path) -> None:
    """Create a synthetic v1 database with users, reports, results, profiles, and change_log."""
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE users (
                id TEXT PRIMARY KEY,
                email TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE TABLE user_sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                revoked_at TEXT
            );
            CREATE TABLE reports (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                file_hash TEXT NOT NULL,
                file_name TEXT NOT NULL,
                report_date TEXT NOT NULL,
                date_source TEXT NOT NULL,
                date_label TEXT,
                lab_name TEXT,
                page_count INTEGER NOT NULL,
                uploaded_at TEXT NOT NULL,
                is_excluded INTEGER NOT NULL DEFAULT 0,
                UNIQUE (user_id, file_hash)
            );
            CREATE TABLE results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL,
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
            CREATE TABLE test_profiles (
                user_id TEXT NOT NULL,
                test_id TEXT NOT NULL,
                times_seen INTEGER NOT NULL,
                times_abnormal INTEGER NOT NULL,
                baseline_value_canonical REAL,
                current_status TEXT NOT NULL,
                streak_length INTEGER NOT NULL,
                first_abnormal_date TEXT,
                last_abnormal_date TEXT,
                last_report_id INTEGER,
                watch_state TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (user_id, test_id)
            );
            CREATE TABLE change_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL,
                previous_report_id INTEGER,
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
            CREATE TABLE analysis_notes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                report_id INTEGER NOT NULL,
                summary_text TEXT NOT NULL,
                model_name TEXT,
                created_at TEXT NOT NULL
            );
            CREATE TABLE report_explanations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                report_id INTEGER NOT NULL,
                report_label TEXT NOT NULL,
                summary_text TEXT NOT NULL,
                source TEXT NOT NULL,
                retried INTEGER NOT NULL DEFAULT 0,
                validation_status TEXT NOT NULL,
                warnings_json TEXT NOT NULL DEFAULT '[]',
                findings_json TEXT NOT NULL DEFAULT '[]',
                report_ids_json TEXT NOT NULL DEFAULT '[]',
                context_fingerprint TEXT NOT NULL,
                model_name TEXT,
                schema_version TEXT NOT NULL DEFAULT '1.0',
                created_at TEXT NOT NULL
            );
            PRAGMA user_version = 1;
            """
        )
        conn.commit()
    finally:
        conn.close()


def _insert_v1_user_and_reports(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO users VALUES ('u1', 'u1@example.com', 'U1', 'hash', 1, '2026-01-01T00:00:00Z'),"
            "('u2', 'u2@example.com', 'U2', 'hash', 1, '2026-01-01T00:00:00Z');"
        )
        conn.execute(
            "INSERT INTO reports (id, user_id, file_hash, file_name, report_date, date_source, page_count, uploaded_at) VALUES "
            "(10, 'u1', 'h10', 'r10.pdf', '2026-01-01', 'parsed', 1, '2026-01-01T00:00:00Z'),"
            "(20, 'u1', 'h20', 'r20.pdf', '2026-02-01', 'parsed', 1, '2026-02-01T00:00:00Z'),"
            "(30, 'u2', 'h30', 'r30.pdf', '2026-02-01', 'parsed', 1, '2026-02-01T00:00:00Z');"
        )
        conn.commit()
    finally:
        conn.close()


def test_migration_collects_ids_from_all_tables_and_preserves_longitudinal_fields(
    tmp_path: Path,
) -> None:
    """Legacy IDs in results, test_profiles, and change_log are all mapped and preserved."""
    db_path = tmp_path / "v1_full.db"
    _create_synthetic_v1_db(db_path)
    _insert_v1_user_and_reports(db_path)

    conn = sqlite3.connect(db_path)
    try:
        # Result in report 10: mapped (CBC_HEMOGLOBIN).
        # Result in report 20: unmapped (NULL test_id) -> report 20 should become needs_review.
        conn.execute(
            "INSERT INTO results (id, report_id, original_name, test_id, canonical_name, value, value_text, unit, unit_normalized, value_canonical, ref_original_text, ref_type, ref_low, ref_high, ref_low_inclusive, ref_high_inclusive, ref_low_canonical, ref_high_canonical, status, parse_status, review_reasons, source_page, source_position, source_method, source_raw_text) VALUES "
            "(101, 10, 'Hemoglobin', 'CBC_HEMOGLOBIN', 'Hemoglobin', 14.0, '14.0', 'g/dL', 'g/dL', 14.0, '13-17', 'TWO_SIDED', 13.0, 17.0, 1, 1, 13.0, 17.0, 'NORMAL', 'VERIFIED', '[]', 1, 1, 'TABLE', 'Hb 14.0'),"
            "(102, 20, 'Mystery Test', NULL, NULL, 5.0, '5.0', 'U/L', NULL, NULL, '', 'MISSING', NULL, NULL, 1, 1, NULL, NULL, 'UNKNOWN', 'NEEDS_REVIEW', '[]', 1, 1, 'TABLE', 'Mystery 5.0');"
        )
        # Profile for ALT_SGPT (present in test_profiles only, not in results).
        conn.execute(
            "INSERT INTO test_profiles VALUES ('u1', 'ALT_SGPT', 3, 2, 45.0, 'HIGH', 2, '2026-01-01', '2026-02-01', 20, 'persistent_abnormal', '2026-02-01T00:00:00Z');"
        )
        # Change log for AST_SGOT (present in change_log only, not in results).
        conn.execute(
            "INSERT INTO change_log (id, report_id, previous_report_id, test_id, label, previous_status, current_status, previous_value_canonical, current_value_canonical, absolute_change, percent_change, range_differs, created_at) VALUES "
            "(501, 20, 10, 'AST_SGOT', 'newly_abnormal', 'NORMAL', 'HIGH', 30.0, 60.0, 30.0, 100.0, 1, '2026-02-01T00:00:00Z');"
        )
        conn.commit()
    finally:
        conn.close()

    report = ensure_schema_and_migrate(db_path)
    assert report.from_version == 1
    assert report.to_version == 2
    assert report.mapped_legacy_ids == 3  # CBC_HEMOGLOBIN, ALT_SGPT, AST_SGOT

    # Repeated migration is a safe no-op.
    repeat = ensure_schema_and_migrate(db_path)
    assert repeat.from_version == 2

    repo = ReportRepository(db_path)
    assert repo.get_report(10).processing_status == "processed"
    assert repo.get_report(20).processing_status == "needs_review"
    assert repo.get_report(30).processing_status == "needs_review"  # 0 results

    prof = repo.get_test_profile("u1", "ALT_SGPT")
    assert prof is not None
    assert (prof.times_seen, prof.times_abnormal, prof.baseline_value_canonical, prof.streak_length, prof.watch_state) == (
        3, 2, 45.0, 2, "persistent_abnormal"
    )

    cl = repo.get_change_log("u1", "AST_SGOT")
    assert len(cl) == 1
    assert (cl[0].report_id, cl[0].previous_report_id, cl[0].absolute_change, cl[0].percent_change, cl[0].range_differs) == (
        20, 10, 30.0, 100.0, True
    )


def test_migration_aborts_and_rolls_back_on_missing_profile_or_changelog_mapping(
    tmp_path: Path,
) -> None:
    """Missing mapping in test_profiles or change_log aborts migration cleanly."""
    for kind in ("profile", "changelog", "orphan_changelog"):
        db_path = tmp_path / f"{kind}.db"
        _create_synthetic_v1_db(db_path)
        _insert_v1_user_and_reports(db_path)
        conn = sqlite3.connect(db_path)
        try:
            if kind == "profile":
                conn.execute(
                    "INSERT INTO test_profiles VALUES ('u1', 'UNKNOWN_PARAM', 1, 0, 1.0, 'NORMAL', 0, NULL, NULL, 10, 'normal', '2026-01-01T00:00:00Z');"
                )
            elif kind == "changelog":
                conn.execute(
                    "INSERT INTO change_log (id, report_id, previous_report_id, test_id, label, current_status, created_at) VALUES "
                    "(1, 20, 10, 'UNKNOWN_PARAM', 'remained_normal', 'NORMAL', '2026-02-01T00:00:00Z');"
                )
            else:
                # Cross-user change_log (report 30 belongs to u2, report 10 belongs to u1).
                conn.execute(
                    "INSERT INTO change_log (id, report_id, previous_report_id, test_id, label, current_status, created_at) VALUES "
                    "(1, 30, 10, 'CBC_HEMOGLOBIN', 'remained_normal', 'NORMAL', '2026-02-01T00:00:00Z');"
                )
            conn.commit()
        finally:
            conn.close()

        with pytest.raises(RuntimeError):
            _migrate_v1_to_v2(db_path)

        with sqlite3.connect(db_path) as check_conn:
            assert check_conn.execute("PRAGMA user_version;").fetchone()[0] == 1
            assert (
                check_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='parameter_registry';"
                ).fetchone()
                is None
            )


def test_migration_preserves_unmapped_result_with_missing_registry_id(tmp_path: Path) -> None:
    """Unmapped legacy test_id in results is preserved with parameter_id=NULL and NEEDS_REVIEW."""
    db_path = tmp_path / "unmapped_res.db"
    _create_synthetic_v1_db(db_path)
    _insert_v1_user_and_reports(db_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO results (id, report_id, original_name, test_id, canonical_name, value, value_text, unit, ref_original_text, ref_type, ref_low_inclusive, ref_high_inclusive, status, parse_status, review_reasons, source_page, source_position, source_method, source_raw_text) VALUES "
            "(77, 10, 'Legacy Foo', 'LEGACY_FOO', NULL, 9.9, '9.9', 'mg/dL', '1-10', 'TWO_SIDED', 1, 1, 'NORMAL', 'VERIFIED', '[]', 1, 1, 'TABLE', 'Legacy Foo 9.9');"
        )
        conn.commit()
    finally:
        conn.close()

    report = ensure_schema_and_migrate(db_path)
    assert report.unmapped_legacy_ids == ["LEGACY_FOO"]

    repo = ReportRepository(db_path)
    res = repo.get_results_for_report(10)[0]
    assert res.id == 77
    assert res.parameter_id is None
    assert res.parse_status == ParseStatus.NEEDS_REVIEW
    assert repo.get_report(10).processing_status == "needs_review"
    mappings = {m.legacy_test_id: m for m in repo.get_legacy_parameter_mappings()}
    assert mappings["LEGACY_FOO"].mapping_status == "unmapped"


def _make_pdf_bytes(table_rows: list[list[str]] | None, extra_lines: list[str] | None = None) -> bytes:
    import io
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=A4)
    c.setFont("Helvetica", 11)
    c.drawString(50, 780, "City Diagnostics Lab")
    c.drawString(50, 760, "Report Date: 10/01/2026")
    y = 735
    for line in extra_lines or []:
        c.drawString(50, y, line)
        y -= 16
    if table_rows:
        t = Table(table_rows, colWidths=[140, 80, 80, 140])
        t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 1, colors.black)]))
        t.wrapOn(c, 440, 400)
        t.drawOn(c, 50, 560)
    c.save()
    return buf.getvalue()


def test_upload_processing_status_policy_all_cases(tmp_path: Path) -> None:
    """Verify processing_status across all 5 upload cases via FastAPI."""
    app = create_app(
        app_settings=AppSettings(database_path=str(tmp_path / "status.db")),
    )
    with TestClient(app) as client:
        reg = client.post(
            "/api/v1/auth/register",
            json={"email": "s@example.com", "password": "Password123!", "full_name": "S"},
        )
        token = reg.json()["data"]["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # 1. All verified results -> processed
        p1 = _make_pdf_bytes([
            ["Test", "Result", "Unit", "Reference Range"],
            ["Hemoglobin", "14.2", "g/dL", "13.0 - 17.0"],
        ])
        r1 = client.post("/api/v1/reports/upload", headers=headers, files={"file": ("r1.pdf", p1, "application/pdf")})
        assert r1.status_code == 201
        assert r1.json()["data"]["processing_status"] == "processed"

        # 2. One or more NEEDS_REVIEW results -> needs_review
        p2 = _make_pdf_bytes([
            ["Test", "Result", "Unit", "Reference Range"],
            ["Hemoglobin", "14.2", "g/dL", ""],
        ])
        r2 = client.post("/api/v1/reports/upload", headers=headers, files={"file": ("r2.pdf", p2, "application/pdf")})
        assert r2.status_code == 201
        assert r2.json()["data"]["processing_status"] == "needs_review"

        # 3. Unparsed rows but all parsed results VERIFIED -> needs_review
        p3 = _make_pdf_bytes([
            ["Test", "Result", "Unit", "Reference Range"],
            ["Hemoglobin", "14.2", "g/dL", "13.0 - 17.0"],
            ["", "unparseable", "extra", "cells"],
        ])
        r3 = client.post("/api/v1/reports/upload", headers=headers, files={"file": ("r3.pdf", p3, "application/pdf")})
        assert r3.status_code == 201
        assert r3.json()["data"]["unparsed_row_count"] >= 1
        assert r3.json()["data"]["processing_status"] == "needs_review"

        # 4. Both NEEDS_REVIEW results and unparsed rows -> needs_review
        p4_both = _make_pdf_bytes([
            ["Test", "Result", "Unit", "Reference Range"],
            ["Hemoglobin", "14.2", "g/dL", ""],
            ["", "unparseable", "extra", "cells"],
        ])
        r4_both = client.post("/api/v1/reports/upload", headers=headers, files={"file": ("r4_both.pdf", p4_both, "application/pdf")})
        assert r4_both.status_code == 201
        assert r4_both.json()["data"]["unparsed_row_count"] >= 1
        assert r4_both.json()["data"]["processing_status"] == "needs_review"

        # 5. No extracted results -> needs_review
        p4 = _make_pdf_bytes(None, extra_lines=["General clinical note: sample received in good condition."])
        r4 = client.post("/api/v1/reports/upload", headers=headers, files={"file": ("r4.pdf", p4, "application/pdf")})
        assert r4.status_code == 201
        assert r4.json()["data"]["extracted_count"] == 0
        assert r4.json()["data"]["processing_status"] == "needs_review"


def test_sqlite_registry_is_runtime_source_of_truth(tmp_path: Path) -> None:
    """SQLite parameter_registry drives parsing, offsets, ambiguity, and deactivation."""
    db_path = tmp_path / "runtime_reg.db"
    repo = ReportRepository(db_path)

    # Add a brand-new parameter with offset conversion and custom alias ONLY in SQLite.
    repo.upsert_parameter(
        ParameterRegistryEntry(
            parameter_id="CUSTOM_TEMP_C",
            canonical_name="Body Temperature",
            display_name="Body Temperature",
            category="Vitals",
            canonical_unit="C",
            plausible_min=30.0,
            plausible_max=45.0,
        )
    )
    # Add an ambiguous alias 'TEMP' shared between two active parameters.
    repo.upsert_parameter(
        ParameterRegistryEntry(
            parameter_id="CUSTOM_ENV_TEMP",
            canonical_name="Room Temperature",
            display_name="Room Temperature",
            category="Env",
            canonical_unit="K",
            plausible_min=250.0,
            plausible_max=330.0,
        )
    )
    with open_connection(db_path) as conn:
        with conn:
            conn.execute(
                "INSERT INTO parameter_aliases (parameter_id, alias_raw, alias_normalized) VALUES "
                "('CUSTOM_TEMP_C', 'Body Temp SQLite', 'body temp sqlite'),"
                "('CUSTOM_TEMP_C', 'TEMP', 'temp'),"
                "('CUSTOM_ENV_TEMP', 'TEMP', 'temp');"
            )
            conn.execute(
                "INSERT INTO unit_conversions (parameter_id, unit_raw, unit_normalized_key, scale_factor, offset_value) VALUES "
                "('CUSTOM_TEMP_C', 'F', 'f', 0.5555555556, -17.7777777778),"
                "('CUSTOM_ENV_TEMP', 'K', 'k', 1.0, 0.0);"
            )
            # Also add a new SQLite-only alias to CBC_HEMOGLOBIN.
            conn.execute(
                "INSERT INTO parameter_aliases (parameter_id, alias_raw, alias_normalized) "
                "VALUES ('CBC_HEMOGLOBIN', 'SQLITE_HB_ALIAS', 'sqlite hb alias');"
            )

    # Deactivate TSH in SQLite and verify re-seeding keeps it inactive.
    assert repo.deactivate_parameter("TSH") is True
    with open_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        seed_parameter_registry_in_tx(conn)
        conn.commit()
    assert repo.get_parameter("TSH").is_active is False

    runtime_catalog = repo.get_active_catalog_entries(active_only=True)
    catalog_ids = {e.parameter_id for e in runtime_catalog}
    assert "TSH" not in catalog_ids
    assert "CUSTOM_TEMP_C" in catalog_ids

    # 1. SQLite-only alias on CBC_HEMOGLOBIN resolves without editing JSON.
    hb_res = build_parsed_result(
        RawResultCandidate(
            name_text="SQLITE_HB_ALIAS",
            value_text="14.5",
            unit_text="g/dL",
            range_text="13.0 - 17.0",
            source=SourceInfo(page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text="row"),
        ),
        runtime_catalog,
    )
    assert hb_res.test_id == "CBC_HEMOGLOBIN"
    assert hb_res.parse_status == ParseStatus.VERIFIED

    # 2. Non-zero offset conversion (98.6 F -> 37.0 C).
    temp_res = build_parsed_result(
        RawResultCandidate(
            name_text="Body Temp SQLite",
            value_text="98.6",
            unit_text="F",
            range_text="97.0 - 99.5",
            source=SourceInfo(page_number=1, position=2, method=ExtractionMethod.TABLE, raw_text="row"),
        ),
        runtime_catalog,
    )
    assert temp_res.test_id == "CUSTOM_TEMP_C"
    assert temp_res.value_canonical == pytest.approx(37.0, abs=1e-4)
    assert temp_res.parse_status == ParseStatus.VERIFIED

    # 3. Ambiguous alias 'TEMP' disambiguated by unit 'F'.
    disambig = build_parsed_result(
        RawResultCandidate(
            name_text="TEMP",
            value_text="98.6",
            unit_text="F",
            range_text="97.0 - 99.5",
            source=SourceInfo(page_number=1, position=3, method=ExtractionMethod.TABLE, raw_text="row"),
        ),
        runtime_catalog,
    )
    assert disambig.test_id == "CUSTOM_TEMP_C"

    # 4. Ambiguous alias 'TEMP' with shared/unmatched unit remains NEEDS_REVIEW.
    ambig = build_parsed_result(
        RawResultCandidate(
            name_text="TEMP",
            value_text="98.6",
            unit_text="X",
            range_text="97.0 - 99.5",
            source=SourceInfo(page_number=1, position=4, method=ExtractionMethod.TABLE, raw_text="row"),
        ),
        runtime_catalog,
    )
    assert ambig.test_id is None
    assert ambig.parse_status == ParseStatus.NEEDS_REVIEW

    # 5. Deactivated parameter TSH is no longer matched by runtime catalog.
    tsh_res = build_parsed_result(
        RawResultCandidate(
            name_text="TSH",
            value_text="2.0",
            unit_text="mIU/L",
            range_text="0.4 - 4.0",
            source=SourceInfo(page_number=1, position=5, method=ExtractionMethod.TABLE, raw_text="row"),
        ),
        runtime_catalog,
    )
    assert tsh_res.test_id is None
    assert tsh_res.parse_status == ParseStatus.NEEDS_REVIEW
