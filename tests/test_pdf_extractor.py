"""Tests for services.pdf_extractor."""

from pathlib import Path

import pytest

from services.errors import NotAPdfError
from services.pdf_extractor import (
    compute_file_hash,
    extract_page_texts,
    extract_raw_table_rows,
    has_readable_text,
    validate_pdf_path,
)


def test_validate_pdf_rejects_missing_file(tmp_path: Path) -> None:
    """Missing paths must raise NotAPdfError."""
    with pytest.raises(NotAPdfError):
        validate_pdf_path(tmp_path / "missing.pdf", max_size_mb=20)


def test_validate_pdf_rejects_wrong_extension(tmp_path: Path) -> None:
    """Non-.pdf extensions must raise NotAPdfError."""
    txt_file = tmp_path / "report.txt"
    txt_file.write_bytes(b"%PDF-1.4\n")
    with pytest.raises(NotAPdfError):
        validate_pdf_path(txt_file, max_size_mb=20)


def test_validate_pdf_rejects_empty_file(tmp_path: Path) -> None:
    """Zero-byte .pdf files must raise NotAPdfError."""
    empty_file = tmp_path / "empty.pdf"
    empty_file.write_bytes(b"")
    with pytest.raises(NotAPdfError):
        validate_pdf_path(empty_file, max_size_mb=20)


def test_validate_pdf_rejects_fake_pdf_header(fake_pdf: Path) -> None:
    """Files without %PDF magic bytes must raise NotAPdfError."""
    with pytest.raises(NotAPdfError):
        validate_pdf_path(fake_pdf, max_size_mb=20)


def test_validate_pdf_rejects_oversized_file(tmp_path: Path) -> None:
    """PDFs exceeding max_size_mb must raise NotAPdfError."""
    big_file = tmp_path / "big.pdf"
    big_file.write_bytes(b"%PDF-1.4\n" + b"0" * (2 * 1024 * 1024))
    with pytest.raises(NotAPdfError):
        validate_pdf_path(big_file, max_size_mb=1)


def test_compute_file_hash_is_deterministic_and_distinct(
    synthetic_report_pdf: Path, blank_pdf: Path
) -> None:
    """Identical files share a hash; different files produce different hashes."""
    assert compute_file_hash(synthetic_report_pdf) == compute_file_hash(
        synthetic_report_pdf
    )
    assert compute_file_hash(synthetic_report_pdf) != compute_file_hash(blank_pdf)


def test_extract_page_texts_and_table_rows(synthetic_report_pdf: Path) -> None:
    """Synthetic report yields page text and 5 table rows with 1-based provenance."""
    page_texts = extract_page_texts(synthetic_report_pdf)
    assert len(page_texts) == 1
    assert "City Diagnostics Laboratory" in page_texts[0]
    assert has_readable_text(page_texts, min_characters=50)

    rows = extract_raw_table_rows(synthetic_report_pdf)
    assert len(rows) == 5
    assert rows[0].page_number == 1
    assert rows[0].row_index == 1
    assert rows[0].cells == ["Test", "Result", "Unit", "Reference Range"]
    assert rows[4].row_index == 5
    assert rows[4].cells[0] == "TSH"


def test_blank_pdf_has_no_readable_text(blank_pdf: Path) -> None:
    """Blank PDF pages produce empty strings and fail readable-text check."""
    page_texts = extract_page_texts(blank_pdf)
    assert page_texts == [""]
    assert not has_readable_text(page_texts, min_characters=50)
