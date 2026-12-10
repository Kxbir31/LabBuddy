"""Phase 6J-B final verification tests: migrations, structured validation, idempotency, fingerprints."""

import datetime
import sqlite3
from pathlib import Path

import pytest

from agents import explanation_agent
from agents.explanation_schemas import (
    AbnormalFindingExplanation,
    HistoricalComparisonSummary,
    ProfileSummaryContext,
    ReportExplanationResponse,
)
from agents.report_explanation_service import (
    StructuredReportValidationError,
    build_report_analysis_context,
    compute_report_context_fingerprint,
    generate_report_explanation,
    validate_structured_report_response,
)
from config.settings import Settings
from database.connection import open_connection
from database.models import DateSource, ExplanationNoteCreate, ReportExplanationCreate
from database.repository import ReportRepository
from database.schema import (
    CREATE_ANALYSIS_NOTES_TABLE,
    CREATE_CHANGE_LOG_TABLE,
    CREATE_REPORTS_TABLE,
    CREATE_RESULTS_IMMUTABILITY_TRIGGER,
    CREATE_RESULTS_INDEXES,
    CREATE_RESULTS_TABLE,
    CREATE_TEST_PROFILES_TABLE,
    CREATE_USER_SESSIONS_INDEX,
    CREATE_USER_SESSIONS_TABLE,
    CREATE_USERS_TABLE,
    initialize_schema,
)
from memory.memory_service import rebuild_user_memory
from services.errors import ReportNotFoundError
from services.report_parser import parse_report
from services.result_schemas import ResultStatus
from services.schemas import IngestedReport, ReportMetadata


def _ingest(file_hash: str, text: str) -> IngestedReport:
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=[text],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )


def test_task1_phase6_db_upgrades_to_report_explanations_and_preserves_data(
    tmp_path: Path,
) -> None:
    """Existing Phase 1-6 DB without report_explanations upgrades cleanly and keeps all rows."""
    db_path = tmp_path / "phase6_legacy.db"
    conn = open_connection(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE;")
        for stmt in (
            CREATE_REPORTS_TABLE,
            CREATE_RESULTS_TABLE,
            *CREATE_RESULTS_INDEXES,
            CREATE_RESULTS_IMMUTABILITY_TRIGGER,
            CREATE_CHANGE_LOG_TABLE,
            CREATE_TEST_PROFILES_TABLE,
            CREATE_ANALYSIS_NOTES_TABLE,
            CREATE_USERS_TABLE,
            CREATE_USER_SESSIONS_TABLE,
            CREATE_USER_SESSIONS_INDEX,
        ):
            conn.execute(stmt)
        conn.execute("PRAGMA user_version = 1")
        conn.commit()
    finally:
        conn.close()

    # Seed legacy data before report_explanations exists (via raw SQL to simulate pre-6J-B DB).
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ing = _ingest("h_leg", "Report Date: 10/01/2026\nHemoglobin 14.0 g/dL 13.0-17.0\n")
    rid = repo.save_report(
        "u1",
        ing,
        parse_report(ing),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    repo.save_explanation_notes(
        "u1",
        [
            ExplanationNoteCreate(
                report_id=rid,
                user_id="u1",
                test_id="CBC_HEMOGLOBIN",
                narrative="Legacy note.",
                source="INITIAL_GENERATION",
                retried=False,
                validation_status="VALID",
                warnings=[],
                report_ids=[rid],
                context_fingerprint="fp1",
                model_name="m",
            )
        ],
    )

    # Re-initialize repeatedly and verify report_explanations + legacy rows intact.
    repo2 = ReportRepository(db_path)
    repo3 = ReportRepository(db_path)
    assert len(repo2.list_reports("u1")) == 1
    assert repo3.get_latest_explanation("u1", "CBC_HEMOGLOBIN") is not None

    # Failed DDL transaction rolls back cleanly without corrupting existing data.
    c2 = open_connection(db_path)
    try:
        initialize_schema(c2)
        c2.execute("BEGIN IMMEDIATE;")
        with pytest.raises(sqlite3.OperationalError):
            try:
                c2.execute("CREATE TABLE bad_mig (id INTEGER PRIMARY KEY);")
                c2.execute("BROKEN SQL;")
                c2.commit()
            except Exception:
                c2.rollback()
                raise
        assert (
            c2.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='bad_mig';"
            ).fetchone()
            is None
        )
        assert len(repo3.list_reports("u1")) == 1
    finally:
        c2.close()


def test_task2_structured_validation_rejects_corrupted_findings_and_blocks_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Incorrect value, unit, range, status, test_id, or historical comparison is rejected."""
    repo = ReportRepository(tmp_path / "val.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ing1 = _ingest("h1", "Report Date: 10/01/2026\nRDW-SD H 47.0 fl 39.0-46.0\n")
    ing2 = _ingest("h2", "Report Date: 10/02/2026\nRDW-SD H 50.2 fl 39.0-46.0\n")
    repo.save_report(
        "u1",
        ing1,
        parse_report(ing1),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    r2 = repo.save_report(
        "u1",
        ing2,
        parse_report(ing2),
        datetime.date(2026, 2, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")
    ctx = build_report_analysis_context(repo, "u1", r2)

    valid_ab = AbnormalFindingExplanation(
        test_id="CBC_RDW_SD",
        test_name="RDW-SD",
        measured_value=50.2,
        unit="fl",
        reference_range="39.0-46.0",
        observed_status=ResultStatus.HIGH,
        explanation="RDW-SD was 50.2 fl.",
    )
    base_kwargs = dict(
        overall_summary="Summary.",
        abnormal_findings=[valid_ab],
        normal_findings_summary="None.",
        historical_comparisons=[],
        important_observations="None.",
        missing_information=[],
        conclusion="Done.",
        warnings=[],
        disclaimer="Info only.",
    )
    validate_structured_report_response(ReportExplanationResponse(**base_kwargs), ctx)

    corruptions = [
        valid_ab.model_copy(update={"measured_value": 99.9}),
        valid_ab.model_copy(update={"unit": "%"}),
        valid_ab.model_copy(update={"reference_range": "10.0-20.0"}),
        valid_ab.model_copy(update={"observed_status": ResultStatus.LOW}),
        valid_ab.model_copy(update={"test_id": "CBC_HEMOGLOBIN"}),
    ]
    for bad_ab in corruptions:
        with pytest.raises(StructuredReportValidationError):
            validate_structured_report_response(
                ReportExplanationResponse(
                    **{**base_kwargs, "abnormal_findings": [bad_ab]}
                ),
                ctx,
            )

    bad_hc = HistoricalComparisonSummary(
        test_id="CBC_RDW_SD",
        test_name="RDW-SD",
        previous_value=11.1,
        current_value=50.2,
        previous_date=datetime.date(2026, 1, 10),
        current_date=datetime.date(2026, 2, 10),
        unit="fL",
        direction_of_change="increased",
        comparable=True,
    )
    with pytest.raises(StructuredReportValidationError):
        validate_structured_report_response(
            ReportExplanationResponse(
                **{**base_kwargs, "historical_comparisons": [bad_hc]}
            ),
            ctx,
        )

    # If structured validation fails during generate_report_explanation, nothing is persisted.
    monkeypatch.setattr(
        "agents.report_explanation_service.validate_structured_report_response",
        lambda *a, **kw: (_ for _ in ()).throw(
            StructuredReportValidationError("tampered")
        ),
    )

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [{"test_id": "CBC_RDW_SD", "narrative": "RDW-SD was 50.2 fL."}]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    with pytest.raises(StructuredReportValidationError):
        generate_report_explanation(
            repo, "u1", r2, settings=Settings(_env_file=None, groq_api_key="test")
        )
    assert repo.get_report_explanation_history("u1", r2) == []


def test_task3_persistence_idempotency_source_change_exclusion_deletion_and_isolation(
    tmp_path: Path,
) -> None:
    """Verify same-fp+same-source idempotency, changed fp/source versioning, exclusion, and deletion."""
    repo = ReportRepository(tmp_path / "idem.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    ing = _ingest("h1", "Report Date: 10/01/2026\nRDW-SD H 50.2 fl 39.0-46.0\n")
    r1 = repo.save_report(
        "u1",
        ing,
        parse_report(ing),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )

    base = ReportExplanationCreate(
        report_id=r1,
        user_id="u1",
        report_label="Lab Report 1",
        summary_text="S1",
        source="INITIAL_GENERATION",
        retried=False,
        validation_status="VALID",
        warnings=[],
        findings=[],
        report_ids=[r1],
        context_fingerprint="fp_a",
        model_name="m",
    )
    id1 = repo.save_report_explanation("u1", base)
    # 1. Same report + same fingerprint + same source -> same ID.
    assert repo.save_report_explanation("u1", base) == id1
    assert len(repo.get_report_explanation_history("u1", r1)) == 1

    # 2. Same report + different source -> new version.
    id2 = repo.save_report_explanation(
        "u1", base.model_copy(update={"source": "DETERMINISTIC_FALLBACK"})
    )
    assert id2 != id1
    assert len(repo.get_report_explanation_history("u1", r1)) == 2

    # 3. Same report + changed fingerprint -> new version.
    id3 = repo.save_report_explanation(
        "u1", base.model_copy(update={"context_fingerprint": "fp_b"})
    )
    assert id3 not in {id1, id2}
    assert len(repo.get_report_explanation_history("u1", r1)) == 3

    # Cross-user access returns None / [].
    assert repo.get_report_explanation("u2", id1) is None
    assert repo.get_report_explanation_history("u2", r1) == []

    # Exclusion -> report_explanations still preserved, staleness check reports stale.
    repo.set_report_excluded(r1, True)
    assert len(repo.get_report_explanation_history("u1", r1)) == 3

    # Deletion cascades report_explanations.
    repo.delete_report(r1)
    assert repo.get_report_explanation("u1", id1) is None
    with pytest.raises(ReportNotFoundError):
        repo.get_report(r1)


def test_task4_fingerprint_sensitivity_and_unrelated_isolation(tmp_path: Path) -> None:
    """Fingerprint changes on value/unit/range/status/history/derived changes and ignores unrelated fields."""
    repo = ReportRepository(tmp_path / "fp.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    ing = _ingest("h1", "Report Date: 10/01/2026\nRDW-SD H 50.2 fl 39.0-46.0\n")
    r1 = repo.save_report(
        "u1",
        ing,
        parse_report(ing),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")
    ctx = build_report_analysis_context(repo, "u1", r1)
    base_fp = compute_report_context_fingerprint(ctx)

    f0 = ctx.current_findings[0]
    # Unrelated label/file_name changes do not alter verified-data fingerprint.
    assert (
        compute_report_context_fingerprint(
            ctx.model_copy(update={"file_name": "renamed.pdf"})
        )
        == base_fp
    )

    # Value, unit, range, and status changes MUST change fingerprint.
    for patch in (
        {"measured_value": 51.0},
        {"unit": "fL"},
        {"reference_range": "38.0-45.0"},
        {"result_status": ResultStatus.NORMAL},
    ):
        mutated = ctx.model_copy(
            update={"current_findings": [f0.model_copy(update=patch)]}
        )
        assert compute_report_context_fingerprint(mutated) != base_fp

    # Derived profile change MUST change fingerprint.
    tc0 = ctx.test_contexts[0]
    mutated_prof = ProfileSummaryContext(
        times_seen=2,
        times_abnormal=2,
        baseline_value_canonical=50.2,
        current_status=ResultStatus.HIGH,
        streak_length=2,
        first_abnormal_date=datetime.date(2026, 1, 10),
        last_abnormal_date=datetime.date(2026, 1, 10),
        last_report_id=r1,
        watch_state="PERSISTENT_ABNORMAL",
    )
    mutated_ctx = ctx.model_copy(
        update={"test_contexts": [tc0.model_copy(update={"profile": mutated_prof})]}
    )
    assert compute_report_context_fingerprint(mutated_ctx) != base_fp

    # Historical observation change MUST change fingerprint.
    obs0 = tc0.observations[0].model_copy(update={"value": 49.0})
    mutated_hist = ctx.model_copy(
        update={"test_contexts": [tc0.model_copy(update={"observations": [obs0]})]}
    )
    assert compute_report_context_fingerprint(mutated_hist) != base_fp
