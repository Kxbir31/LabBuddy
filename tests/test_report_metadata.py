"""Tests for services.report_metadata."""

import datetime

import pytest

from services.report_metadata import find_lab_name, find_report_date, parse_date_text


@pytest.mark.parametrize(
    ("raw_text", "expected"),
    [
        ("05/12/2026", datetime.date(2026, 12, 5)),
        ("05-12-2026", datetime.date(2026, 12, 5)),
        ("05.12.2026", datetime.date(2026, 12, 5)),
        ("05 Dec 2026", datetime.date(2026, 12, 5)),
        ("5 December 2026", datetime.date(2026, 12, 5)),
        ("2026-12-05", datetime.date(2026, 12, 5)),
    ],
)
def test_parse_date_text_supported_formats(
    raw_text: str, expected: datetime.date
) -> None:
    """All documented date formats parse to the expected date."""
    assert parse_date_text(raw_text, day_first=True) == expected


def test_parse_date_text_respects_day_first_flag() -> None:
    """Ambiguous numeric dates swap day and month based on day_first."""
    assert parse_date_text("03/04/2026", day_first=True) == datetime.date(2026, 4, 3)
    assert parse_date_text("03/04/2026", day_first=False) == datetime.date(2026, 3, 4)


def test_find_report_date_prefers_collection_over_report_date() -> None:
    """Collection date wins over report date regardless of order in text."""
    pages = ["Report Date: 06/12/2026\nCollection Date: 05/12/2026"]
    result = find_report_date(pages, day_first=True)
    assert result is not None
    assert result.value == datetime.date(2026, 12, 5)
    assert result.label == "collection date"


def test_find_report_date_returns_none_for_unlabeled_date() -> None:
    """Unlabeled dates must never be guessed."""
    pages = ["Printed on 05/12/2026\nHemoglobin 14.2 g/dL"]
    assert find_report_date(pages, day_first=True) is None


def test_find_lab_name_extracts_header_or_returns_none() -> None:
    """Lab name is extracted when a keyword matches and None otherwise."""
    assert find_lab_name(["Apex Pathology Lab\nReport"]) == "Apex Pathology Lab"
    assert find_lab_name(["Patient: Jane Doe\nHemoglobin 14.0"]) is None
