"""Day 1 tests: semantic chunking, metadata architecture, and scoped vector store."""

from __future__ import annotations

import datetime
import io
from pathlib import Path

from fastapi.testclient import TestClient
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from app.config import AppSettings
from app.main import create_app
from database.models import DateSource
from database.repository import ReportRepository
from retrieval.chunker import chunk_laboratory_report
from retrieval.schemas import ChunkContentType
from retrieval.vector_store import VectorStore
from services.report_parser import parse_report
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


def _build_digital_pdf(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=letter)
    y = 750
    for line in lines:
        c.drawString(50, y, line)
        y -= 18
    c.save()
    return buf.getvalue()


def _pr(
    test_id: str | None,
    name: str,
    value: float | None,
    unit: str,
    low: float | None,
    high: float | None,
    status: ResultStatus,
    page: int = 1,
    position: int = 1,
) -> ParsedResult:
    ref = (
        ParsedRange(
            range_type=RangeType.TWO_SIDED,
            low=low,
            high=high,
            original_text=f"{low} - {high}",
        )
        if low is not None and high is not None
        else ParsedRange(range_type=RangeType.MISSING, original_text="")
    )
    return ParsedResult(
        original_name=name,
        test_id=test_id,
        canonical_name=name,
        value=value,
        value_text=str(value) if value is not None else "",
        unit=unit,
        unit_normalized=unit.lower() if unit else None,
        value_canonical=value,
        reference=ref,
        ref_low_canonical=low,
        ref_high_canonical=high,
        status=status,
        parse_status=ParseStatus.VERIFIED,
        source=SourceInfo(
            page_number=page,
            position=position,
            method=ExtractionMethod.TEXT_LINE,
            raw_text=f"{name} {value} {unit}",
        ),
    )


def test_semantic_chunker_preserves_units_ranges_statuses_and_sections() -> None:
    """Chunks keep value/unit/range/status together, respect sections, and retain repeated tests."""
    ing = IngestedReport(
        file_name="multi_section_cbc.pdf",
        file_hash="hash_multi_1",
        page_texts=[
            (
                "Metro Lab\n"
                "Report Date: 15/03/2026\n"
                "Complete Blood Count\n"
                "RDW-SD 50.2 fL 39.0 - 46.0\n"
                "Hemoglobin 11.4 g/dL 13.0 - 17.0\n"
                "Custom Marker 42 U/L\n"
                "Interpretation\n"
                "Red cell distribution width is mildly above the laboratory reference interval. "
                "Clinical correlation with iron studies and peripheral smear is recommended by your physician.\n"
            )
        ],
        raw_rows=[],
        metadata=ReportMetadata(
            report_date=None, lab_name="Metro Lab", page_count=1
        ),
    )
    results = [
        _pr("CBC_RDW_SD", "RDW-SD", 50.2, "fL", 39.0, 46.0, ResultStatus.HIGH, position=1),
        _pr("CBC_RDW_SD", "RDW-SD", 50.4, "fL", 39.0, 46.0, ResultStatus.HIGH, position=2),
        _pr("CBC_HEMOGLOBIN", "Hemoglobin", 11.4, "g/dL", 13.0, 17.0, ResultStatus.LOW, position=3),
        _pr(None, "Custom Marker", 42.0, "U/L", None, None, ResultStatus.UNKNOWN, position=4),
    ]

    chunks = chunk_laboratory_report(
        user_id="user_1",
        report_id=7,
        report_date=datetime.date(2026, 3, 15),
        file_name="multi_section_cbc.pdf",
        lab_name="Metro Lab",
        ingested=ing,
        parsed_results=results,
        historical_comparisons=[
            "Hemoglobin changed from 10.8 g/dL (2026-01-10) to 11.4 g/dL (2026-03-15)."
        ],
    )

    assert len(chunks) >= 4
    types = {c.metadata.content_type for c in chunks}
    assert ChunkContentType.REPORT_HEADER in types
    assert ChunkContentType.NARRATIVE_SECTION in types
    assert ChunkContentType.HISTORICAL_COMPARISON in types

    # Verify repeated RDW-SD observations both keep value + unit + range + HIGH status intact.
    cbc_chunks = [
        c
        for c in chunks
        if "CBC_RDW_SD" in c.metadata.test_ids
        and c.metadata.content_type in (ChunkContentType.TEST_GROUP, ChunkContentType.TEST_OBSERVATION)
    ]
    assert cbc_chunks
    cbc_text = "\n".join(c.text for c in cbc_chunks)
    assert "50.2 fL | Reference Range: 39.0 - 46.0 | Status: HIGH" in cbc_text
    assert "50.4 fL | Reference Range: 39.0 - 46.0 | Status: HIGH" in cbc_text
    assert "11.4 g/dL | Reference Range: 13.0 - 17.0 | Status: LOW" in cbc_text

    # Verify missing range / UNKNOWN marker is preserved.
    unk_chunks = [c for c in chunks if "Custom Marker" in c.text]
    assert unk_chunks
    assert any("Status: UNKNOWN" in c.text and "Not provided" in c.text for c in unk_chunks)

    # Verify narrative section kept its heading and metadata.
    narr = [c for c in chunks if c.metadata.content_type == ChunkContentType.NARRATIVE_SECTION]
    assert any(c.metadata.section_name == "Interpretation" for c in narr)
    for idx, ch in enumerate(chunks):
        assert ch.metadata.user_id == "user_1"
        assert ch.metadata.report_id == 7
        assert ch.metadata.chunk_index == idx
        assert ch.metadata.document_type == "laboratory_report"
        assert ch.metadata.source_reference.startswith("multi_section_cbc.pdf")


def test_vector_store_scopes_isolation_idempotency_and_cascade(tmp_path: Path) -> None:
    """User-level, report-level, cross-user isolation, idempotency, and deletion cascades work."""
    db_path = tmp_path / "vec_day1.db"
    repo = ReportRepository(db_path)
    store = VectorStore(db_path)

    ing_a1 = IngestedReport(
        file_name="aug_a.pdf",
        file_hash="ha1",
        page_texts=["Report Date: 01/08/2026\nHemoglobin L 11.2 g/dL 13.0 - 17.0\n"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="Lab A", page_count=1),
    )
    ing_a2 = IngestedReport(
        file_name="nov_a.pdf",
        file_hash="ha2",
        page_texts=["Report Date: 30/11/2026\nRDW-SD H 50.2 fl 39.0 - 46.0\n"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="Lab A", page_count=1),
    )
    ing_b1 = IngestedReport(
        file_name="other_b.pdf",
        file_hash="hb1",
        page_texts=["Report Date: 05/11/2026\nFasting Glucose H 145 mg/dL 70 - 99\n"],
        raw_rows=[],
        metadata=ReportMetadata(report_date=None, lab_name="Lab B", page_count=1),
    )

    ra1 = repo.save_report("user_a", ing_a1, parse_report(ing_a1), datetime.date(2026, 8, 1), DateSource.PARSED)
    ra2 = repo.save_report("user_a", ing_a2, parse_report(ing_a2), datetime.date(2026, 11, 30), DateSource.PARSED)
    rb1 = repo.save_report("user_b", ing_b1, parse_report(ing_b1), datetime.date(2026, 11, 5), DateSource.PARSED)

    chunks_a1 = chunk_laboratory_report(
        user_id="user_a",
        report_id=ra1,
        report_date=datetime.date(2026, 8, 1),
        file_name="aug_a.pdf",
        lab_name="Lab A",
        ingested=ing_a1,
        parsed_results=parse_report(ing_a1).results,
    )
    chunks_a2 = chunk_laboratory_report(
        user_id="user_a",
        report_id=ra2,
        report_date=datetime.date(2026, 11, 30),
        file_name="nov_a.pdf",
        lab_name="Lab A",
        ingested=ing_a2,
        parsed_results=parse_report(ing_a2).results,
    )
    chunks_b1 = chunk_laboratory_report(
        user_id="user_b",
        report_id=rb1,
        report_date=datetime.date(2026, 11, 5),
        file_name="other_b.pdf",
        lab_name="Lab B",
        ingested=ing_b1,
        parsed_results=parse_report(ing_b1).results,
    )

    count_a1 = store.upsert_report_chunks("user_a", ra1, chunks_a1)
    # Duplicate upsert must be idempotent.
    assert store.upsert_report_chunks("user_a", ra1, chunks_a1) == count_a1
    store.upsert_report_chunks("user_a", ra2, chunks_a2)
    store.upsert_report_chunks("user_b", rb1, chunks_b1)

    # User-level scope returns both user_a reports, never user_b.
    all_a = store.query_chunks("user_a", "Hemoglobin RDW-SD", top_k=10)
    assert {c.metadata.report_id for c in all_a} == {ra1, ra2}
    assert all(c.metadata.user_id == "user_a" for c in all_a)
    assert not any("Fasting Glucose" in c.text for c in all_a)

    # Report-level scope isolates strictly to ra1.
    only_ra1 = store.query_chunks("user_a", "RDW-SD Hemoglobin", report_id=ra1, top_k=10)
    assert only_ra1
    assert {c.metadata.report_id for c in only_ra1} == {ra1}

    # Cross-user report-level query returns nothing.
    assert store.query_chunks("user_b", "Hemoglobin", report_id=ra1, top_k=5) == []
    assert store.get_chunks("user_b", report_id=ra1) == []

    # Deleting report ra1 cascades to remove its chunks while keeping ra2.
    repo.delete_report(ra1)
    assert store.get_chunks("user_a", report_id=ra1) == []
    assert len(store.get_chunks("user_a", report_id=ra2)) > 0

    # Deleting all user_a data removes remaining chunks while leaving user_b intact.
    repo.delete_all_user_data("user_a")
    assert store.get_chunks("user_a") == []
    assert len(store.get_chunks("user_b")) > 0


def test_pdf_upload_automatically_indexes_semantic_chunks(tmp_path: Path) -> None:
    """Uploading a digital PDF via API persists SQLite results and indexes chunks."""
    db_path = tmp_path / "upload_day1.db"
    app = create_app(AppSettings(database_path=str(db_path), environment="test"))
    client = TestClient(app)

    reg = client.post(
        "/api/v1/auth/register",
        json={
            "email": "day1_user@example.com",
            "password": "StrongPassword123!",
            "full_name": "Day One User",
        },
    )
    assert reg.status_code == 201
    token = reg.json()["data"]["access_token"]
    user_id = reg.json()["data"]["user"]["id"]
    headers = {"Authorization": f"Bearer {token}"}

    pdf_bytes = _build_digital_pdf(
        [
            "Metro Diagnostic Lab",
            "Report Date: 15/03/2026",
            "RDW-SD H 50.2 fl 39.0 - 46.0",
            "Hemoglobin 14.2 g/dL 13.0 - 17.0",
            "Interpretation",
            "Mild elevation in RDW-SD noted with normal hemoglobin concentration.",
        ]
    )
    up = client.post(
        "/api/v1/reports/upload",
        headers=headers,
        files={"file": ("cbc_day1.pdf", pdf_bytes, "application/pdf")},
    )
    assert up.status_code == 201
    report_id = up.json()["data"]["report"]["id"]

    store = VectorStore(db_path)
    chunks = store.get_chunks(user_id, report_id=report_id)
    assert len(chunks) >= 2
    hits = store.query_chunks(user_id, "RDW-SD 50.2 fl HIGH", report_id=report_id, top_k=3)
    assert hits
    assert any("50.2" in h.text and "HIGH" in h.text for h in hits)
