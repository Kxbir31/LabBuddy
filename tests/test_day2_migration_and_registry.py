"""Comprehensive Day 2 migration, parameter registry, constraint, and regression tests."""

import datetime
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from database.connection import open_connection
from database.migrations import (
    _migrate_v1_to_v2,
    ensure_schema_and_migrate,
    seed_parameter_registry_in_tx,
)
from database.models import DateSource, ParameterRegistryEntry
from database.repository import ReportRepository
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

BACKUP_V1_PATH = Path(__file__).resolve().parent.parent / "data" / "labbuddy.db.v1.bak"


def test_v1_backup_migration_preserves_all_data_and_longitudinal_parity(
    tmp_path: Path,
) -> None:
    """Migrate a copy of the v1 production backup and verify 100% data & longitudinal parity."""
    if not BACKUP_V1_PATH.exists():
        pytest.skip("data/labbuddy.db.v1.bak not present")

    db_copy = tmp_path / "labbuddy_copy.db"
    shutil.copy2(BACKUP_V1_PATH, db_copy)

    # Capture pre-migration raw values & longitudinal baseline from v1 copy.
    with sqlite3.connect(db_copy) as pre_conn:
        pre_conn.row_factory = sqlite3.Row
        assert pre_conn.execute("PRAGMA user_version;").fetchone()[0] == 1
        pre_results = [
            dict(r)
            for r in pre_conn.execute(
                "SELECT id, report_id, original_name, test_id, value, value_text, unit, "
                "ref_original_text, status, source_raw_text FROM results ORDER BY id;"
            ).fetchall()
        ]
        pre_reports = [
            dict(r)
            for r in pre_conn.execute(
                "SELECT id, user_id, file_hash, report_date FROM reports ORDER BY id;"
            ).fetchall()
        ]

    report = ensure_schema_and_migrate(db_copy)
    assert report.from_version == 1
    assert report.to_version == 3
    assert report.seeded_parameters == 45
    assert report.mapped_legacy_ids == 42
    assert report.unmapped_legacy_ids == []
    assert report.wal_mode in {"wal", "memory"}

    # Repeated migration is a safe no-op.
    repeat = ensure_schema_and_migrate(db_copy)
    assert repeat.from_version == 3
    assert repeat.to_version == 3

    with open_connection(db_copy) as post_conn:
        assert post_conn.execute("PRAGMA user_version;").fetchone()[0] == 3
        assert post_conn.execute("PRAGMA foreign_key_check;").fetchall() == []

        post_reports = [
            dict(r)
            for r in post_conn.execute(
                "SELECT id, user_id, file_hash, report_date FROM reports ORDER BY id;"
            ).fetchall()
        ]
        assert post_reports == pre_reports

        post_results = [
            dict(r)
            for r in post_conn.execute(
                "SELECT id, report_id, original_name, parameter_id, value, value_text, unit, "
                "ref_original_text, status, parse_status, source_raw_text FROM results ORDER BY id;"
            ).fetchall()
        ]
        assert len(post_results) == 273
        for pre_r, post_r in zip(pre_results, post_results):
            assert pre_r["id"] == post_r["id"]
            assert pre_r["report_id"] == post_r["report_id"]
            assert pre_r["original_name"] == post_r["original_name"]
            assert pre_r["value"] == post_r["value"]
            assert pre_r["value_text"] == post_r["value_text"]
            assert pre_r["unit"] == post_r["unit"]
            assert pre_r["ref_original_text"] == post_r["ref_original_text"]
            assert pre_r["status"] == post_r["status"]
            assert pre_r["source_raw_text"] == post_r["source_raw_text"]
            if pre_r["test_id"] is None:
                assert post_r["parameter_id"] is None
                assert post_r["parse_status"] == "NEEDS_REVIEW"
            else:
                assert post_r["parameter_id"] == pre_r["test_id"]

    repo = ReportRepository(db_copy)
    assert len(repo.get_legacy_parameter_mappings()) == 42
    assert len(repo.list_parameters()) == 45


def test_simulated_migration_failure_rolls_back_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure mid-migration rolls back registry seeding and leaves user_version=1."""
    if not BACKUP_V1_PATH.exists():
        pytest.skip("data/labbuddy.db.v1.bak not present")

    db_copy = tmp_path / "rollback_test.db"
    shutil.copy2(BACKUP_V1_PATH, db_copy)

    def _boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("Simulated mid-migration failure")

    monkeypatch.setattr("database.migrations._rebuild_results_in_tx", _boom)

    with pytest.raises(RuntimeError, match="Simulated mid-migration failure"):
        _migrate_v1_to_v2(db_copy)

    with sqlite3.connect(db_copy) as conn:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 1
        reg = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='parameter_registry';"
        ).fetchone()
        assert reg is None
        assert conn.execute("SELECT COUNT(*) FROM results;").fetchone()[0] == 273


def test_registry_ambiguous_aliases_seeding_idempotency_and_deprecation(
    tmp_path: Path,
) -> None:
    """Ambiguous aliases return all candidates; seeding preserves is_active=0; ON DELETE RESTRICT works."""
    db_path = tmp_path / "registry.db"
    repo = ReportRepository(db_path)

    # Idempotent re-seeding creates no duplicates and preserves deactivated status.
    assert repo.deactivate_parameter("TSH") is True
    with open_connection(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE;")
        seed_parameter_registry_in_tx(conn)
        conn.commit()
    tsh = repo.get_parameter("TSH")
    assert tsh is not None
    assert tsh.is_active is False

    # Ambiguous alias across two parameters returns both candidates.
    repo.upsert_parameter(
        ParameterRegistryEntry(
            parameter_id="CUSTOM_IRON_SAT",
            canonical_name="Iron Saturation",
            display_name="Iron Saturation",
            category="Iron",
            canonical_unit="%",
            plausible_min=0.0,
            plausible_max=100.0,
        )
    )
    with open_connection(db_path) as conn:
        with conn:
            conn.execute(
                "INSERT INTO parameter_aliases (parameter_id, alias_raw, alias_normalized) "
                "VALUES ('SERUM_IRON', 'FE', 'fe'), ('CUSTOM_IRON_SAT', 'FE', 'fe') "
                "ON CONFLICT DO NOTHING;"
            )
    candidates = repo.resolve_parameter_aliases("FE")
    assert {c.parameter_id for c in candidates} == {"SERUM_IRON", "CUSTOM_IRON_SAT"}

    # Unit conversion retrieval.
    conv = repo.resolve_unit_conversion("CBC_HEMOGLOBIN", "gm/dL")
    assert conv is not None
    assert conv.scale_factor == 1.0
    assert conv.offset_value == 0.0

    # ON DELETE RESTRICT prevents deleting a parameter referenced by aliases/results.
    with open_connection(db_path) as conn:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "DELETE FROM parameter_registry WHERE parameter_id = 'CBC_HEMOGLOBIN';"
            )


def test_cross_user_ownership_and_json_constraints(tmp_path: Path) -> None:
    """Composite FKs, ownership triggers, JSON checks, and enum checks reject invalid data."""
    db_path = tmp_path / "constraints.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")

    ing = IngestedReport(
        file_name="r1.pdf",
        file_hash="h_r1",
        page_texts=["p1"],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=LabeledDate(
                value=datetime.date(2026, 5, 1), label="Date", is_ambiguous=False
            ),
            lab_name="Lab",
            page_count=1,
        ),
    )
    out = ParseOutcome(
        results=[
            ParsedResult(
                original_name="Hemoglobin",
                test_id="CBC_HEMOGLOBIN",
                canonical_name="Hemoglobin",
                value=14.0,
                value_text="14.0",
                unit="g/dL",
                unit_normalized="g/dL",
                value_canonical=14.0,
                reference=ParsedRange(
                    low=12.0,
                    high=16.0,
                    range_type=RangeType.TWO_SIDED,
                    original_text="12 - 16",
                ),
                ref_low_canonical=12.0,
                ref_high_canonical=16.0,
                status=ResultStatus.NORMAL,
                parse_status=ParseStatus.VERIFIED,
                source=SourceInfo(
                    page_number=1,
                    position=1,
                    method=ExtractionMethod.TABLE,
                    raw_text="Hb 14.0",
                ),
            )
        ],
        unparsed_rows=[],
    )
    r1 = repo.save_report(
        "u1",
        ing,
        out,
        datetime.date(2026, 5, 1),
        DateSource.PARSED,
        processing_status="processed",
        extraction_metadata={"unparsed_row_count": 0},
    )
    stored = repo.get_report(r1)
    assert stored.processing_status == "processed"
    assert stored.extraction_metadata == {"unparsed_row_count": 0}

    with open_connection(db_path) as conn:
        # Cross-user report_explanations rejected.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO report_explanations (user_id, report_id, report_label, summary_text, source, validation_status, context_fingerprint, created_at) "
                "VALUES ('u2', ?, 'R1', 'sum', 'LLM', 'VALID', 'fp', '2026-05-01T00:00:00Z');",
                (r1,),
            )

        # Cross-user change_log rejected.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO change_log (user_id, report_id, previous_report_id, parameter_id, label, current_status, created_at) "
                "VALUES ('u2', ?, NULL, 'CBC_HEMOGLOBIN', 'remained_normal', 'NORMAL', '2026-05-01T00:00:00Z');",
                (r1,),
            )

        # Cross-user test_profiles.last_report_id rejected by ownership trigger.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO test_profiles (user_id, parameter_id, times_seen, times_abnormal, current_status, streak_length, last_report_id, watch_state, updated_at) "
                "VALUES ('u2', 'CBC_HEMOGLOBIN', 1, 0, 'NORMAL', 0, ?, 'normal', '2026-05-01T00:00:00Z');",
                (r1,),
            )

        # Invalid JSON rejected.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE reports SET extraction_metadata_json = '{bad json' WHERE id = ?;",
                (r1,),
            )
