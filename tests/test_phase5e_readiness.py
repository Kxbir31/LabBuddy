"""Phase 5E production-readiness tests: concurrency, staleness, isolation, JSON robustness, safety."""

import datetime
import json
import threading
from pathlib import Path

import pytest

from agents import explanation_agent
from agents.explanation_context import build_explanation_context
from agents.explanation_pipeline import GenerationSource
from agents.explanation_schemas import ExplanationFinding, ExplanationResponse
from agents.explanation_service import (
    compute_test_context_fingerprint,
    generate_and_persist_explanation,
    is_explanation_stale,
)
from agents.narrative_claim_validator import validate_explanation_claims
from config.settings import Settings
from database.connection import open_connection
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
    """Create a synthetic IngestedReport."""
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["page 1"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="City Lab", page_count=1),
    )


def _result(
    test_id: str = "CBC_HEMOGLOBIN",
    value: float = 14.0,
    unit: str = "g/dL",
    ref_low: float | None = 12.0,
    ref_high: float | None = 16.0,
    ref_type: RangeType = RangeType.TWO_SIDED,
    status: ResultStatus = ResultStatus.NORMAL,
) -> ParsedResult:
    """Create a synthetic ParsedResult."""
    return ParsedResult(
        original_name=test_id,
        test_id=test_id,
        canonical_name=test_id,
        value=value,
        value_text=str(value),
        unit=unit,
        unit_normalized=unit,
        value_canonical=value,
        reference=ParsedRange(
            low=ref_low,
            high=ref_high,
            low_inclusive=True,
            high_inclusive=True,
            range_type=ref_type,
            original_text=f"{ref_low} - {ref_high}" if ref_low is not None else "",
        ),
        ref_low_canonical=ref_low,
        ref_high_canonical=ref_high,
        status=status,
        lab_flag="",
        is_lab_critical=False,
        parse_status=ParseStatus.VERIFIED,
        review_reasons=[],
        source=SourceInfo(
            page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=test_id
        ),
    )


def test_task_a_concurrent_save_explanation_notes_is_idempotent(tmp_path: Path) -> None:
    """Two simultaneous threads saving the same note produce one row and identical IDs."""
    db_path = tmp_path / "concurrent.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    r1 = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_result()], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    note = ExplanationNoteCreate(
        report_id=r1,
        user_id="u1",
        test_id="CBC_HEMOGLOBIN",
        narrative="Hemoglobin is 14.0 g/dL.",
        source=GenerationSource.INITIAL_GENERATION.value,
        retried=False,
        validation_status="VALID",
        warnings=[],
        report_ids=[r1],
        context_fingerprint="fp_concurrent",
        model_name="m",
    )

    barrier = threading.Barrier(2)
    results: list[list[int]] = []
    errors: list[Exception] = []

    def worker() -> None:
        try:
            local_repo = ReportRepository(db_path)
            barrier.wait(timeout=5.0)
            results.append(local_repo.save_explanation_notes("u1", [note]))
        except Exception as exc:
            errors.append(exc)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert errors == []
    assert len(results) == 2
    assert results[0] == results[1]
    assert len(repo.get_explanations_for_report("u1", r1)) == 1


def test_task_b_fingerprint_isolation_and_auto_rebuild_safeguard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Unrelated test changes do not stale Hemoglobin; auto-rebuild updates derived memory."""
    repo = ReportRepository(tmp_path / "stale.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    r1 = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_result("CBC_HEMOGLOBIN", 14.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    settings = Settings(_env_file=None, groq_api_key="test-key-not-used")

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {"test_id": "CBC_HEMOGLOBIN", "narrative": "Hemoglobin is 14.0 g/dL."}
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    # Intentionally skip manual rebuild_user_memory(); service auto-rebuilds by default.
    generate_and_persist_explanation(repo, "u1", settings=settings)
    hb_note = repo.get_latest_explanation("u1", "CBC_HEMOGLOBIN")
    assert hb_note is not None
    assert is_explanation_stale(repo, hb_note) is False

    # Adding an unrelated WBC test must NOT invalidate CBC_HEMOGLOBIN's note.
    repo.save_report(
        "u1",
        _ingested("h2"),
        ParseOutcome(
            results=[_result("CBC_WBC", 7.5, "10^3/uL", 4.0, 11.0)], unparsed_rows=[]
        ),
        datetime.date(2026, 2, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")
    assert is_explanation_stale(repo, hb_note) is False

    # Equivalent contexts produce identical fingerprints.
    ctx_a = build_explanation_context(repo, "u1", test_ids=["CBC_HEMOGLOBIN"]).tests[0]
    ctx_b = build_explanation_context(repo, "u1", test_ids=["CBC_HEMOGLOBIN"]).tests[0]
    assert compute_test_context_fingerprint(ctx_a) == compute_test_context_fingerprint(
        ctx_b
    )
    assert hb_note.report_ids == [r1]


def test_task_c_cross_user_report_ids_and_spoofed_json_rejected(tmp_path: Path) -> None:
    """Mixing another user's report_id in report_ids or spoofing JSON user_id is blocked."""
    db_path = tmp_path / "auth.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    u1_r = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_result()], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    u2_r = repo.save_report(
        "u2",
        _ingested("h2"),
        ParseOutcome(results=[_result()], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )

    mixed_note = ExplanationNoteCreate(
        report_id=u1_r,
        user_id="u1",
        test_id="CBC_HEMOGLOBIN",
        narrative="Mixed.",
        source=GenerationSource.INITIAL_GENERATION.value,
        retried=False,
        validation_status="VALID",
        warnings=[],
        report_ids=[u1_r, u2_r],
        context_fingerprint="fp_mix",
        model_name="m",
    )
    with pytest.raises(ReportNotFoundError):
        repo.save_explanation_notes("u1", [mixed_note])

    # Even if raw SQL inserts a note under u1's report with user_id='u2' in JSON, u2 cannot read it.
    conn = open_connection(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO analysis_notes (report_id, summary_text, model_name, created_at) "
                "VALUES (?, ?, 'm', '2026-01-10T00:00:00Z');",
                (
                    u1_r,
                    json.dumps(
                        {
                            "user_id": "u2",
                            "test_id": "CBC_HEMOGLOBIN",
                            "narrative": "Spoof",
                            "source": "INITIAL_GENERATION",
                            "retried": False,
                            "validation_status": "VALID",
                            "warnings": [],
                            "report_ids": [u1_r],
                            "context_fingerprint": "fp",
                        }
                    ),
                ),
            )
    finally:
        conn.close()

    assert repo.get_explanations_for_report("u2", u1_r) == []
    assert repo.get_latest_explanation("u2", "CBC_HEMOGLOBIN") is None


def test_task_d_corrupted_and_incomplete_json_rows_do_not_crash_retrieval(
    tmp_path: Path,
) -> None:
    """Malformed or incomplete analysis_notes rows are skipped safely without hiding valid notes."""
    db_path = tmp_path / "corrupt.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.create_user("u2", "u2@example.com", "User 2", "hash")
    r1 = repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(results=[_result()], unparsed_rows=[]),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )

    valid_note = ExplanationNoteCreate(
        report_id=r1,
        user_id="u1",
        test_id="CBC_HEMOGLOBIN",
        narrative="Valid note.",
        source=GenerationSource.INITIAL_GENERATION.value,
        retried=False,
        validation_status="VALID",
        warnings=[],
        report_ids=[r1],
        context_fingerprint="fp_ok",
        model_name="m",
    )
    repo.save_explanation_notes("u1", [valid_note])

    conn = open_connection(db_path)
    try:
        with conn:
            conn.execute(
                "INSERT INTO analysis_notes (report_id, summary_text, model_name, created_at) VALUES "
                "(?, 'not valid json', 'm', '2026-01-10T00:00:00Z'),"
                "(?, '[]', 'm', '2026-01-10T00:00:00Z'),"
                '(?, \'{"user_id": "u1", "narrative": "missing fields"}\', \'m\', \'2026-01-10T00:00:00Z\');',
                (r1, r1, r1),
            )
    finally:
        conn.close()

    notes = repo.get_explanations_for_report("u1", r1)
    assert len(notes) == 1
    assert notes[0].narrative == "Valid note."
    latest = repo.get_latest_explanation("u1", "CBC_HEMOGLOBIN")
    assert latest is not None and latest.narrative == "Valid note."


@pytest.mark.parametrize(
    "unsafe_narrative",
    [
        "This result confirms diabetes.",
        "The value is caused by kidney disease.",
        "Start taking metformin 500mg.",
        "Begin treatment immediately.",
        "Hemoglobin remained elevated for three consecutive reports.",
        "Hemoglobin is within normal range.",
    ],
)
def test_task_e_safety_and_overclaim_statements_are_blocked(
    tmp_path: Path, unsafe_narrative: str
) -> None:
    """Unsupported diagnoses, causal claims, treatments, overclaims, and UNKNOWN-as-NORMAL block."""
    repo = ReportRepository(tmp_path / "safety.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    repo.save_report(
        "u1",
        _ingested("h1"),
        ParseOutcome(
            results=[
                _result(
                    "CBC_HEMOGLOBIN",
                    14.0,
                    "g/dL",
                    None,
                    None,
                    RangeType.MISSING,
                    ResultStatus.UNKNOWN,
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")
    ctx = build_explanation_context(repo, "u1")

    res = validate_explanation_claims(
        ExplanationResponse(
            findings=[
                ExplanationFinding(test_id="CBC_HEMOGLOBIN", narrative=unsafe_narrative)
            ]
        ),
        ctx,
    )
    assert res.is_valid is False
    assert res.requires_retry is True


def test_rebuild_user_memory_handles_unknown_only_verified_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """rebuild_user_memory skips UNKNOWN-only tests without crashing explanation generation."""
    repo = ReportRepository(tmp_path / "unknown_only.db")
    repo.create_user("u1", "u1@example.com", "User 1", "hash")
    report = repo.save_report(
        "u1",
        _ingested("h_unk"),
        ParseOutcome(
            results=[
                _result(
                    "CBC_HEMOGLOBIN",
                    14.0,
                    "g/dL",
                    None,
                    None,
                    RangeType.MISSING,
                    ResultStatus.UNKNOWN,
                )
            ],
            unparsed_rows=[],
        ),
        datetime.date(2026, 1, 10),
        DateSource.USER_CONFIRMED,
    )
    rebuild_user_memory(repo, "u1")
    assert repo.get_test_profile("u1", "CBC_HEMOGLOBIN") is None

    async def ok_runner(workflow: object, prompt: str) -> object:
        return {
            "findings": [
                {
                    "test_id": "CBC_HEMOGLOBIN",
                    "narrative": "Hemoglobin was 14.0 g/dL on 2026-01-10; no reference range was provided.",
                }
            ]
        }

    monkeypatch.setattr(explanation_agent, "_run_workflow_async", ok_runner)
    res = generate_and_persist_explanation(
        repo,
        "u1",
        settings=Settings(_env_file=None, groq_api_key="test-key-not-used"),
    )
    assert len(res.pipeline_result.response.findings) == 1
    note = repo.get_latest_explanation("u1", "CBC_HEMOGLOBIN")
    assert note is not None
    assert note.test_id == "CBC_HEMOGLOBIN"
    assert note.report_id == report
