"""Tests for memory.memory_service and derived memory persistence."""

import datetime
import sqlite3
from pathlib import Path

import pytest

from database import repository as repo_module
from database.models import DateSource
from database.repository import ReportRepository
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


def _ingested(file_hash: str) -> IngestedReport:
    """Build a minimal IngestedReport for memory service tests."""
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["page 1"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )


def _result(
    test_id: str | None = "CBC_HEMOGLOBIN",
    value: float = 14.0,
    ref_low: float = 12.0,
    ref_high: float = 16.0,
    status: ResultStatus = ResultStatus.NORMAL,
    parse_status: ParseStatus = ParseStatus.VERIFIED,
) -> ParsedResult:
    """Build a ParsedResult for memory service tests."""
    return ParsedResult(
        original_name="Hemoglobin",
        test_id=test_id,
        canonical_name="Hemoglobin" if test_id else None,
        value=value,
        value_text=str(value),
        unit="g/dL",
        unit_normalized="g/dL" if test_id else None,
        value_canonical=value if test_id else None,
        reference=ParsedRange(
            low=ref_low,
            high=ref_high,
            low_inclusive=True,
            high_inclusive=True,
            range_type=RangeType.TWO_SIDED,
            original_text=f"{ref_low} - {ref_high}",
        ),
        ref_low_canonical=ref_low if test_id else None,
        ref_high_canonical=ref_high if test_id else None,
        status=status,
        lab_flag="",
        is_lab_critical=False,
        parse_status=parse_status,
        review_reasons=[] if parse_status == ParseStatus.VERIFIED else ["missing_unit"],
        source=SourceInfo(
            page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text="Hb"
        ),
    )


def test_rebuild_creates_profiles_transitions_and_is_idempotent(tmp_path: Path) -> None:
    """Repeated rebuilds produce identical values without duplicates or episodic changes."""
    repo = ReportRepository(tmp_path / "mem.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r1 = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(
            results=[_result(value=11.5, status=ResultStatus.LOW)], unparsed_rows=[]
        ),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    r2 = repo.save_report(
        "u1",
        _ingested("h2"),
        ParseOutcome(
            results=[_result(value=14.0, status=ResultStatus.NORMAL)], unparsed_rows=[]
        ),
        datetime.date(2026, 2, 10),
        DateSource.USER_CONFIRMED,
    )

    rebuild_user_memory(repo, "u1")
    rebuild_user_memory(repo, "u1")

    profile = repo.get_test_profile("u1", "CBC_HEMOGLOBIN")
    assert profile is not None
    assert profile.times_seen == 2
    assert profile.baseline_value_canonical == 11.5
    assert profile.watch_state == "normal"

    transitions = repo.get_change_log("u1", "CBC_HEMOGLOBIN")
    assert len(transitions) == 1
    assert transitions[0].previous_report_id == r1
    assert transitions[0].report_id == r2
    assert transitions[0].label == "returned_to_normal"
    assert repo.get_results_for_report(r1)[0].value == 11.5


def test_rebuild_ignores_unverified_unmapped_and_excluded_or_deleted(
    tmp_path: Path,
) -> None:
    """NEEDS_REVIEW, unmapped, excluded, and deleted reports are handled cleanly."""
    repo = ReportRepository(tmp_path / "filter.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r1 = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(
            results=[_result(value=14.0, status=ResultStatus.NORMAL)], unparsed_rows=[]
        ),
        datetime.date(2026, 1, 1),
        DateSource.USER_CONFIRMED,
    )
    r2 = repo.save_report(
        "u1",
        _ingested("h2"),
        ParseOutcome(
            results=[_result(value=11.0, status=ResultStatus.LOW)], unparsed_rows=[]
        ),
        datetime.date(2026, 2, 1),
        DateSource.USER_CONFIRMED,
    )
    r3 = repo.save_report(
        "u1",
        _ingested("h3"),
        ParseOutcome(
            results=[
                _result(value=14.5, status=ResultStatus.NORMAL),
                _result(
                    value=99.0,
                    status=ResultStatus.HIGH,
                    parse_status=ParseStatus.NEEDS_REVIEW,
                ),
                _result(test_id=None, value=5.0),
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 3, 1),
        DateSource.USER_CONFIRMED,
    )

    rebuild_user_memory(repo, "u1")
    assert [t.label for t in repo.get_change_log("u1")] == [
        "newly_abnormal",
        "returned_to_normal",
    ]

    repo.set_report_excluded(r2, True)
    rebuild_user_memory(repo, "u1")
    transitions = repo.get_change_log("u1")
    assert len(transitions) == 1
    assert (transitions[0].previous_report_id, transitions[0].report_id) == (r1, r3)
    assert transitions[0].label == "remained_normal"

    repo.delete_report(r2)
    rebuild_user_memory(repo, "u1")
    assert len(repo.get_change_log("u1")) == 1

    repo.delete_all_user_data("u1")
    rebuild_user_memory(repo, "u1")
    assert repo.get_test_profile("u1", "CBC_HEMOGLOBIN") is None
    assert repo.get_change_log("u1") == []


def test_rebuild_is_atomic_and_isolated_by_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failed profile or transition insert rolls back without affecting old memory or other users."""
    repo = ReportRepository(tmp_path / "atomic.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_result(value=14.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.USER_CONFIRMED,
    )
    repo.save_report(
        "u1",
        _ingested("h2"),
        ParseOutcome(results=[_result(value=15.0)], unparsed_rows=[]),
        datetime.date(2026, 2, 1),
        DateSource.USER_CONFIRMED,
    )
    repo.save_report(
        "u2",
        _ingested("h3"),
        ParseOutcome(results=[_result(value=13.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.USER_CONFIRMED,
    )
    repo.save_report(
        "u2",
        _ingested("h4"),
        ParseOutcome(results=[_result(value=16.0)], unparsed_rows=[]),
        datetime.date(2026, 2, 1),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")
    rebuild_user_memory(repo, "u2")

    def boom_profile(connection: sqlite3.Connection, profile: object) -> None:
        raise RuntimeError("simulated profile failure")

    with monkeypatch.context() as mp:
        mp.setattr(repo_module, "_insert_profile_row", boom_profile)
        with pytest.raises(RuntimeError, match="simulated profile failure"):
            rebuild_user_memory(repo, "u1")

    assert repo.get_test_profile("u1", "CBC_HEMOGLOBIN") is not None
    assert len(repo.get_change_log("u1")) == 1

    def boom_transition(connection: sqlite3.Connection, transition: object) -> None:
        raise RuntimeError("simulated transition failure")

    with monkeypatch.context() as mp:
        mp.setattr(repo_module, "_insert_transition_row", boom_transition)
        with pytest.raises(RuntimeError, match="simulated transition failure"):
            rebuild_user_memory(repo, "u1")

    assert repo.get_test_profile("u1", "CBC_HEMOGLOBIN") is not None
    assert len(repo.get_change_log("u1")) == 1
    assert repo.get_test_profile("u2", "CBC_HEMOGLOBIN") is not None
    assert len(repo.get_change_log("u2")) == 1
