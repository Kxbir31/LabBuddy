"""Day 5 tests for P1-5 (repository duplicate cleanup and atomic upload + memory rebuild)."""

import ast
import datetime
import io
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.main import create_app
from database.connection import open_connection
from database.models import DateSource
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

ROOT = Path(__file__).resolve().parent.parent


def _build_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _ingested(file_hash: str) -> IngestedReport:
    return IngestedReport(
        file_name=f"{file_hash}.pdf",
        file_hash=file_hash,
        page_texts=["Report"],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=LabeledDate(
                value=datetime.date(2026, 4, 1), label="Report Date", is_ambiguous=False
            ),
            lab_name="City Lab",
            page_count=1,
        ),
    )


def _hb_result(value: float) -> ParsedResult:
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
            low=13.0, high=17.0, range_type=RangeType.TWO_SIDED, original_text="13.0 - 17.0"
        ),
        ref_low_canonical=13.0,
        ref_high_canonical=17.0,
        status=ResultStatus.NORMAL if 13.0 <= value <= 17.0 else ResultStatus.LOW,
        parse_status=ParseStatus.VERIFIED,
        review_reasons=[],
        source=SourceInfo(
            page_number=1, position=1, method=ExtractionMethod.TABLE, raw_text=f"Hb {value}"
        ),
    )


def test_repository_has_no_shadowed_duplicate_methods() -> None:
    """P1-5A: ReportRepository defines every method name uniquely (no dead shadowed copies)."""
    src = (ROOT / "database" / "repository.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    repo_cls = next(
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "ReportRepository"
    )
    method_names = [
        node.name
        for node in repo_cls.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    ]
    duplicates = sorted(
        {name for name in method_names if method_names.count(name) > 1}
    )
    assert duplicates == []


def test_save_report_with_rebuild_memory_is_single_transaction_and_rolls_back(
    tmp_path: Path,
) -> None:
    """P1-5B: save_report(..., rebuild_memory=True) commits or rolls back all tables atomically."""
    db_path = tmp_path / "atomic_tx.db"
    repo = ReportRepository(db_path)
    repo.create_user("u1", "u1@example.com", "User One", "hash1")
    repo.create_user("u2", "u2@example.com", "User Two", "hash2")

    # Seed baseline reports for both users.
    r1 = repo.save_report(
        "u1",
        _ingested("u1_r1"),
        ParseOutcome(results=[_hb_result(12.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 1),
        DateSource.PARSED,
        rebuild_memory=True,
    )
    r_u2 = repo.save_report(
        "u2",
        _ingested("u2_r1"),
        ParseOutcome(results=[_hb_result(15.0)], unparsed_rows=[]),
        datetime.date(2026, 1, 5),
        DateSource.PARSED,
        rebuild_memory=True,
    )
    assert r1 > 0 and r_u2 > 0
    assert repo.get_test_profile("u1", "CBC_HEMOGLOBIN").times_seen == 1

    # Simulate failure during derived memory rebuild inside the same transaction.
    def _fail_rebuild(conn: sqlite3.Connection, uid: str) -> None:
        # Confirm report row is visible inside uncommitted transaction before failure.
        assert conn.execute("SELECT COUNT(*) FROM reports WHERE user_id = ?;", (uid,)).fetchone()[0] == 2
        raise RuntimeError("simulated memory rebuild crash")

    with pytest.raises(RuntimeError, match="simulated memory rebuild crash"):
        repo.save_report(
            "u1",
            _ingested("u1_r2"),
            ParseOutcome(results=[_hb_result(14.0)], unparsed_rows=[]),
            datetime.date(2026, 2, 1),
            DateSource.PARSED,
            rebuild_memory=True,
            memory_rebuilder=_fail_rebuild,
        )

    # Report 2, its results, new profiles, and change_log entries must all be absent.
    assert len(repo.list_reports("u1")) == 1
    assert repo.get_test_profile("u1", "CBC_HEMOGLOBIN").times_seen == 1
    assert repo.get_change_log("u1", "CBC_HEMOGLOBIN") == []

    # User 2 remains completely unaffected.
    assert len(repo.list_reports("u2")) == 1
    assert repo.get_test_profile("u2", "CBC_HEMOGLOBIN").times_seen == 1

    conn = open_connection(db_path)
    try:
        assert conn.execute("PRAGMA user_version;").fetchone()[0] == 4
        assert conn.execute("PRAGMA foreign_key_check;").fetchall() == []
    finally:
        conn.close()


def test_http_upload_atomicity_preserves_prior_memory_and_isolates_users(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """HTTP upload rolls back both report/results and profiles/change_log on memory failure."""
    db_path = tmp_path / "http_atomic.db"
    app = create_app(AppSettings(_env_file=None, database_path=str(db_path), environment="test"))

    with TestClient(app, raise_server_exceptions=False) as client:
        tok_a = client.post(
            "/api/v1/auth/register",
            json={"email": "a@example.com", "password": "Password123!", "full_name": "Alice"},
        ).json()["data"]["access_token"]
        tok_b = client.post(
            "/api/v1/auth/register",
            json={"email": "b@example.com", "password": "Password123!", "full_name": "Bob"},
        ).json()["data"]["access_token"]
        h_a = {"Authorization": f"Bearer {tok_a}"}
        h_b = {"Authorization": f"Bearer {tok_b}"}

        pdf1 = _build_pdf(["City Lab", "Report Date: 2026-01-10", "Hemoglobin 12.0 g/dL 13.0-17.0"])
        pdf_b = _build_pdf(["City Lab", "Report Date: 2026-01-12", "Hemoglobin 14.8 g/dL 13.0-17.0"])
        assert (
            client.post("/api/v1/reports/upload", headers=h_a, files={"file": ("a1.pdf", pdf1, "application/pdf")}).status_code
            == 201
        )
        assert (
            client.post("/api/v1/reports/upload", headers=h_b, files={"file": ("b1.pdf", pdf_b, "application/pdf")}).status_code
            == 201
        )

        # Fail inside transactional memory rebuild.
        monkeypatch.setattr(
            app.state.repository,
            "_rebuild_derived_memory_in_tx",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("tx failure")),
        )
        pdf2 = _build_pdf(["City Lab", "Report Date: 2026-02-10", "Hemoglobin 14.5 g/dL 13.0-17.0"])
        fail_resp = client.post(
            "/api/v1/reports/upload",
            headers=h_a,
            files={"file": ("a2.pdf", pdf2, "application/pdf")},
        )
        assert fail_resp.status_code == 422
        assert fail_resp.json()["error"]["code"] == "processing_error"
        assert "tx failure" not in fail_resp.text

        # Only report 1 remains for Alice, with 1 observation and 0 transitions; Bob untouched.
        assert len(client.get("/api/v1/reports", headers=h_a).json()["data"]["items"]) == 1
        assert len(client.get("/api/v1/reports", headers=h_b).json()["data"]["items"]) == 1
        hb_a = client.get("/api/v1/analytics/tests/CBC_HEMOGLOBIN", headers=h_a).json()["data"]
        assert len(hb_a["measurements"]) == 1
        assert hb_a["transitions"] == []
