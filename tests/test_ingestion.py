"""Tests for services.ingestion."""

import datetime
from pathlib import Path

import pytest

from config.settings import Settings
from services.errors import ScannedPdfError, UnreadablePdfError
from services.ingestion import SCANNED_PDF_MESSAGE, ingest_report
from services.pdf_extractor import compute_file_hash


def test_ingest_report_full_pipeline(synthetic_report_pdf: Path) -> None:
    """Full pipeline returns expected hash, table rows, and metadata."""
    report = ingest_report(synthetic_report_pdf, settings=Settings())

    assert report.file_name == synthetic_report_pdf.name
    assert report.file_hash == compute_file_hash(synthetic_report_pdf)
    assert len(report.page_texts) == 1
    assert len(report.raw_rows) == 5
    assert report.metadata.page_count == 1
    assert report.metadata.lab_name == "City Diagnostics Laboratory"
    assert report.metadata.report_date is not None
    assert report.metadata.report_date.value == datetime.date(2026, 12, 5)
    assert report.metadata.report_date.label == "collection date"


def test_ingest_report_rejects_blank_pdf_as_scanned(blank_pdf: Path) -> None:
    """Blank PDFs raise ScannedPdfError with the user-facing message."""
    with pytest.raises(ScannedPdfError, match=SCANNED_PDF_MESSAGE):
        ingest_report(blank_pdf, settings=Settings())


def test_ingest_report_same_file_twice_produces_same_hash(
    synthetic_report_pdf: Path,
) -> None:
    """Ingesting the same file twice yields identical file_hash values."""
    first = ingest_report(synthetic_report_pdf, settings=Settings())
    second = ingest_report(synthetic_report_pdf, settings=Settings())
    assert first.file_hash == second.file_hash


def test_ingest_report_rejects_truncated_pdf(truncated_pdf: Path) -> None:
    """Truncated PDFs raise UnreadablePdfError."""
    with pytest.raises(UnreadablePdfError):
        ingest_report(truncated_pdf, settings=Settings())


def test_ingest_report_rejects_encrypted_pdf(encrypted_pdf: Path) -> None:
    """Password-protected PDFs raise UnreadablePdfError."""
    with pytest.raises(UnreadablePdfError):
        ingest_report(encrypted_pdf, settings=Settings())
