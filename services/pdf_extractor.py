"""Low-level PDF validation, hashing, and raw text/table extraction."""

import hashlib
from pathlib import Path
from typing import Any

import pdfplumber
from pdfminer.pdftypes import PDFException
from pdfminer.psparser import PSException
from pdfplumber.utils.exceptions import PdfminerException

from services.errors import NotAPdfError, UnreadablePdfError
from services.schemas import RawTableRow

BYTES_PER_MEGABYTE = 1024 * 1024
HASH_CHUNK_SIZE = 65536
PDF_MAGIC_BYTES = b"%PDF"
UNREADABLE_PDF_MESSAGE = (
    "This PDF is corrupted or password-protected, so it cannot be read."
)
PDF_READ_ERRORS = (PdfminerException, PDFException, PSException)


def validate_pdf_path(file_path: Path, max_size_mb: int) -> None:
    """Validate that file_path points to a non-empty, size-bounded PDF file."""
    if not file_path.is_file():
        raise NotAPdfError(f"PDF file not found: {file_path}")
    if file_path.suffix.lower() != ".pdf":
        raise NotAPdfError(f"Expected a .pdf file, got: {file_path.name}")

    file_size = file_path.stat().st_size
    if file_size == 0:
        raise NotAPdfError(f"PDF file is empty: {file_path.name}")
    if file_size > max_size_mb * BYTES_PER_MEGABYTE:
        raise NotAPdfError(
            f"PDF exceeds {max_size_mb} MB limit: {file_path.name}"
        )

    with file_path.open("rb") as handle:
        header = handle.read(len(PDF_MAGIC_BYTES))
    if header != PDF_MAGIC_BYTES:
        raise NotAPdfError(f"File does not have a %PDF header: {file_path.name}")


def compute_file_hash(file_path: Path) -> str:
    """Return the SHA-256 hex digest of the file, read in fixed-size chunks."""
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        chunk = handle.read(HASH_CHUNK_SIZE)
        while chunk:
            digest.update(chunk)
            chunk = handle.read(HASH_CHUNK_SIZE)
    return digest.hexdigest()


def extract_page_texts(file_path: Path) -> list[str]:
    """Extract raw text for each page, using an empty string for blank pages."""
    page_texts: list[str] = []
    try:
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                page_texts.append(page.extract_text() or "")
    except PDF_READ_ERRORS as exc:
        raise UnreadablePdfError(UNREADABLE_PDF_MESSAGE) from exc
    return page_texts


def has_readable_text(page_texts: list[str], min_characters: int) -> bool:
    """Return True when total non-whitespace characters meet min_characters."""
    total_characters = sum(len("".join(text.split())) for text in page_texts)
    return total_characters >= min_characters


def _clean_row(raw_cells: list[str | None]) -> list[str]:
    """Normalize table cells by converting None to empty string and stripping."""
    return [(cell or "").strip() for cell in raw_cells]


def _extract_rows_from_page(page: Any, page_number: int) -> list[RawTableRow]:
    """Extract non-empty table rows from a single pdfplumber page."""
    rows: list[RawTableRow] = []
    row_index = 0
    for table in page.extract_tables():
        for raw_cells in table:
            cleaned = _clean_row(raw_cells)
            if not any(cleaned):
                continue
            row_index += 1
            rows.append(
                RawTableRow(
                    page_number=page_number,
                    row_index=row_index,
                    cells=cleaned,
                )
            )
    return rows


def extract_raw_table_rows(file_path: Path) -> list[RawTableRow]:
    """Extract non-empty table rows from all pages with 1-based provenance."""
    raw_rows: list[RawTableRow] = []
    try:
        with pdfplumber.open(file_path) as pdf:
            for page_number, page in enumerate(pdf.pages, start=1):
                raw_rows.extend(_extract_rows_from_page(page, page_number))
    except PDF_READ_ERRORS as exc:
        raise UnreadablePdfError(UNREADABLE_PDF_MESSAGE) from exc
    return raw_rows
