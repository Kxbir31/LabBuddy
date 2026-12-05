"""Orchestration pipeline for raw PDF blood-report ingestion."""

import logging
from pathlib import Path

from config.settings import Settings, get_settings
from services.errors import ScannedPdfError
from services.pdf_extractor import (
    compute_file_hash,
    extract_page_texts,
    extract_raw_table_rows,
    has_readable_text,
    validate_pdf_path,
)
from services.report_metadata import find_lab_name, find_report_date
from services.schemas import IngestedReport, ReportMetadata

SCANNED_PDF_MESSAGE = (
    "This PDF has no readable text, so it may be a scan. "
    "Please upload the original digital report."
)

logger = logging.getLogger(__name__)


def ingest_report(
    file_path: Path, settings: Settings | None = None
) -> IngestedReport:
    """Validate, hash, and extract raw text, rows, and metadata from a PDF."""
    active_settings = settings or get_settings()

    logger.info("Validating PDF path: %s", file_path.name)
    validate_pdf_path(file_path, active_settings.max_pdf_size_mb)

    file_hash = compute_file_hash(file_path)
    logger.info("Computed SHA-256 hash for %s", file_path.name)

    page_texts = extract_page_texts(file_path)
    logger.info("Extracted text from %d page(s)", len(page_texts))

    if not has_readable_text(page_texts, active_settings.min_readable_characters):
        raise ScannedPdfError(SCANNED_PDF_MESSAGE)

    raw_rows = extract_raw_table_rows(file_path)
    logger.info("Extracted %d raw table row(s)", len(raw_rows))

    metadata = ReportMetadata(
        report_date=find_report_date(page_texts, active_settings.date_day_first),
        lab_name=find_lab_name(page_texts),
        page_count=len(page_texts),
    )
    logger.info("Extracted metadata for %s", file_path.name)

    return IngestedReport(
        file_name=file_path.name,
        file_hash=file_hash,
        page_texts=page_texts,
        raw_rows=raw_rows,
        metadata=metadata,
    )
