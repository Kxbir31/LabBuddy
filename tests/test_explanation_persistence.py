"""Tests for Phase 5D explanation persistence, staleness, and end-to-end integration."""

import datetime
import sqlite3
from pathlib import Path

import pytest

from agents import explanation_agent
from agents.explanation_pipeline import GenerationSource
from agents.explanation_service import (
    generate_and_persist_explanation,
    is_explanation_stale,
)
from config.settings import Settings
from database import repository as repo_module
from database.models import DateSource, ExplanationNoteCreate
from database.repository import ReportRepository
from memory.memory_service import rebuild_user_memory
from services.errors import ReportNotFoundError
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


def _ingested(file_hash: str) -> IngestedReport:
    """Create a synthetic IngestedReport for persistence tests."""
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["page 1"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )


def _hb_result(value: float, status: ResultStatus) -> ParsedResult:
    """Create a synthetic Hemoglobin ParsedResult."""
    return ParsedResult(
        original_name="Hemoglobin",
        test_id="CBC_HEMOGLOBIN",
        canonical_name="Hemoglobin",
        value=value,
        value_text=str(value),
        unit="g/dL",
        unit_normalized="g/dL",
        value_canonical=value,
        reference=ParsedRange(
            low=12.0,
            high=16.0,
            low_inclusive=True,
            high_inclusive=True,
            range_type=RangeType.TWO_SIDED,
            original_text="12.0 - 16.0",
        ),
        ref_low_canonical=12.0,
        ref_high_canonical=16.0,
        status=status,
        lab_flag="",
        is_lab_critical=False,
        parse_status=ParseStatus.VERIFIED,
        review_reasons=[],
        source=SourceInfo(
            page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text="Hb"
        ),
    )


def _seed_two_reports(repo: ReportRepository, user_id: str = "u1") -> tuple[int, int]:
    """Save two chronological Hemoglobin reports and rebuild longitudinal memory."""
    r1 = repo.save_report(
        user_id,
        _ingested("h1"),
        ParseOutcome(results=[_hb_result(11.2, ResultStatus.LOW)], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    r2 = repo.save_report(
        user_id,
        _ingested("h2"),
        ParseOutcome(results=[_hb_result(12.5, ResultStatus.NORMAL)], unparsed_rows=[]),
        datetime.date(2026, 3, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, user_id)
    return r1, r2


def test_end_to_end_initial_retry_and_fallback_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exercise full pipeline + persistence for INITIAL, RETRY, and FALLBACK sources."""
    repo = ReportRepository(tmp_path / "e2e.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r1, r2 = _seed_two_reports(repo, "u1")
    settings = Settings(_env_file=None, groq_api_key="test-key-not-used")

    # 1. INITIAL_GENERATION with a WARN issue (bare number 999)
    async def ok_with_warn(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin increased by 1.3 g/dL to 12.5 g/dL (ref 999).",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_with_warn)
    out1 = generate_and_persist_explanation(repo, "u1", settings=settings)
    assert out1.pipeline_result.source == GenerationSource.INITIAL_GENERATION
    assert len(out1.saved_note_ids) == 1

    # Idempotent repeat call returns same note ID without duplicating rows
    out1_dup = generate_and_persist_explanation(repo, "u1", settings=settings)
    assert out1_dup.saved_note_ids == out1.saved_note_ids
    assert len(repo.get_explanation_history("u1", "CBC_HEMOGLOBIN")) == 1

    latest = repo.get_latest_explanation("u1", "CBC_HEMOGLOBIN")
    assert latest is not None
    assert latest.source == GenerationSource.INITIAL_GENERATION.value
    assert latest.report_ids == [r1, r2]
    assert latest.report_id == r2
    assert len(latest.warnings) >= 1
    assert is_explanation_stale(repo, latest) is False

    # 2. RETRY_GENERATION (first call returns wrong number, second call fixes it)
    calls = 0

    async def retry_succeeds(workflow: object, prompt: str) -> object:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {
                "findings": [
                    {
                        "test_id": "CBC_HEMOGLOBIN",
                        "narrative": "Hemoglobin is 99.0 g/dL.",
                    }
                ]
            }
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin is 12.5 g/dL and returned to normal.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", retry_succeeds)
    out2 = generate_and_persist_explanation(repo, "u1", settings=settings)
    assert out2.pipeline_result.source == GenerationSource.RETRY_GENERATION
    assert out2.pipeline_result.retried is True

    # 3. DETERMINISTIC_FALLBACK (both calls fail validation; bad prose never persisted)
    async def always_bad(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "BAD_PROSE 999 g/dL."}
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", always_bad)
    out3 = generate_and_persist_explanation(repo, "u1", settings=settings)
    assert out3.pipeline_result.source == GenerationSource.DETERMINISTIC_FALLBACK
    fallback_notes = repo.get_explanation_history(
        "u1", "CBC_HEMOGLOBIN", source=GenerationSource.DETERMINISTIC_FALLBACK.value
    )
    assert len(fallback_notes) == 1
    assert "BAD_PROSE" not in fallback_notes[0].narrative
    assert len(repo.get_explanations_for_report("u1", r2)) == 3

    # Original episodic results remain completely unchanged
    assert repo.get_results_for_report(r1)[0].value == 11.2
    assert repo.get_results_for_report(r2)[0].value == 12.5


def test_stale_detection_on_exclude_delete_and_new_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stored notes become stale when a report is excluded, deleted, or superseded."""
    repo = ReportRepository(tmp_path / "stale.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r1, r2 = _seed_two_reports(repo, "u1")
    settings = Settings(_env_file=None, groq_api_key="test-key-not-used")

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Hemoglobin is 12.5 g/dL."}
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    generate_and_persist_explanation(repo, "u1", settings=settings)
    note = repo.get_latest_explanation("u1", "CBC_HEMOGLOBIN")
    assert note is not None and is_explanation_stale(repo, note) is False

    # Excluding r1 makes the note stale
    repo.set_report_excluded(r1, True)
    rebuild_user_memory(repo, "u1")
    assert is_explanation_stale(repo, note) is True

    # Re-including r1 restores matching context
    repo.set_report_excluded(r1, False)
    rebuild_user_memory(repo, "u1")
    assert is_explanation_stale(repo, note) is False

    # Adding a 3rd report makes the note stale
    repo.save_report(
        "u1",
        _ingested("h3"),
        ParseOutcome(results=[_hb_result(13.5, ResultStatus.NORMAL)], unparsed_rows=[]),
        datetime.date(2026, 6, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")
    assert is_explanation_stale(repo, note) is True

    # Deleting r2 cascades and removes its notes
    repo.delete_report(r2)
    assert repo.get_explanations_for_report("u1", r2) == []


def test_atomic_rollback_and_user_isolation_for_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed multi-note save rolls back atomically, and users cannot access each other's notes."""
    repo = ReportRepository(tmp_path / "iso.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    _, r2 = _seed_two_reports(repo, "u1")
    u2_r = repo.save_report(
        "u2",
        _ingested("u2_h1"),
        ParseOutcome(results=[_hb_result(14.0, ResultStatus.NORMAL)], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )

    note_a = ExplanationNoteCreate(
        report_id=r2,
        user_id="u1",
        test_id="CBC_HEMOGLOBIN",
        narrative="Note A.",
        source=GenerationSource.INITIAL_GENERATION.value,
        retried=False,
        validation_status="VALID",
        warnings=[],
        report_ids=[r2],
        context_fingerprint="fp_a",
        model_name="m",
    )
    note_b = note_a.model_copy(
        update={"context_fingerprint": "fp_b", "narrative": "Note B."}
    )

    orig_insert = repo_module._insert_analysis_note_row
    calls = 0

    def fail_on_second(
        conn: sqlite3.Connection, rid: int, sj: str, mn: str | None, ca: str
    ) -> int:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("boom on second note")
        return orig_insert(conn, rid, sj, mn, ca)

    with monkeypatch.context() as mp:
        mp.setattr(repo_module, "_insert_analysis_note_row", fail_on_second)
        with pytest.raises(RuntimeError, match="boom on second note"):
            repo.save_explanation_notes("u1", [note_a, note_b])

    assert repo.get_explanations_for_report("u1", r2) == []

    # User isolation: u2 cannot save onto u1's report or read u1's notes
    with pytest.raises(ReportNotFoundError):
        repo.save_explanation_notes("u2", [note_a.model_copy(update={"user_id": "u2"})])

    repo.save_explanation_notes("u1", [note_a])
    assert repo.get_latest_explanation("u2", "CBC_HEMOGLOBIN") is None
    assert repo.get_explanations_for_report("u2", r2) == []
    assert repo.get_explanations_for_report("u2", u2_r) == []
