"""Tests for services.report_metadata."""

import datetime

import pytest

from services.report_metadata import (
    find_lab_name,
    find_report_date,
    get_trusted_report_date,
    is_ambiguous_numeric_date,
    parse_date_text,
)
from services.schemas import LabeledDate, ReportMetadata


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


@pytest.mark.parametrize(
    ("raw_text", "expected"),
    [
        ("03/04/2026", True),
        ("03-04-2026", True),
        ("03.04.2026", True),
        ("05/05/2026", False),
        ("25/04/2026", False),
        ("05 Dec 2026", False),
        ("2026-04-03", False),
    ],
)
def test_is_ambiguous_numeric_date_rules(raw_text: str, expected: bool) -> None:
    """Ambiguous only when both first numbers are <= 12 and different."""
    assert is_ambiguous_numeric_date(raw_text) is expected


def test_find_report_date_sets_is_ambiguous_flag() -> None:
    """find_report_date propagates ambiguity from the matched date text."""
    ambiguous = find_report_date(["Collection Date: 03/04/2026"], day_first=True)
    clear = find_report_date(["Collection Date: 25/04/2026"], day_first=True)
    assert ambiguous is not None and ambiguous.is_ambiguous is True
    assert clear is not None and clear.is_ambiguous is False


def test_get_trusted_report_date_policy() -> None:
    """Trusted date returns date only when present and unambiguous."""
    clear = ReportMetadata(
        report_date=LabeledDate(
            value=datetime.date(2026, 4, 25),
            label="collection date",
            is_ambiguous=False,
        ),
        lab_name=None,
        page_count=1,
    )
    ambiguous = ReportMetadata(
        report_date=LabeledDate(
            value=datetime.date(2026, 4, 3), label="collection date", is_ambiguous=True
        ),
        lab_name=None,
        page_count=1,
    )
    missing = ReportMetadata(report_date=None, lab_name=None, page_count=1)
    assert get_trusted_report_date(clear) == datetime.date(2026, 4, 25)
    assert get_trusted_report_date(ambiguous) is None
    assert get_trusted_report_date(missing) is None
