"""Best-effort extraction of report date and lab name from PDF page text."""

import datetime
import re

from services.schemas import LabeledDate, ReportMetadata

DATE_LABEL_PRIORITY = (
    "sample collection date",
    "collection date",
    "collected on",
    "collected",
    "report date",
    "reported on",
    "reported",
    "registered on",
)

LAB_NAME_KEYWORDS = (
    "lab",
    "labs",
    "laboratory",
    "laboratories",
    "diagnostic",
    "diagnostics",
    "pathology",
    "hospital",
    "clinic",
)

MAX_HEADER_LINES = 10

DATE_TOKEN_PATTERN = (
    r"(?:\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}[./-]\d{1,2}[./-]\d{4}"
    r"|\d{1,2}\s+[A-Za-z]+\s+\d{4})"
)

AMBIGUOUS_NUMERIC_PATTERN = re.compile(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$")

DAY_FIRST_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y")
MONTH_FIRST_FORMATS = ("%m/%d/%Y", "%m-%d-%Y", "%m.%d.%Y")
UNAMBIGUOUS_FORMATS = ("%Y-%m-%d", "%d %b %Y", "%d %B %Y")


def is_ambiguous_numeric_date(text: str) -> bool:
    """Return True when a numeric date has two distinct parts both <= 12."""
    cleaned = " ".join(text.strip().split())
    match = AMBIGUOUS_NUMERIC_PATTERN.match(cleaned)
    if match is None:
        return False
    first = int(match.group(1))
    second = int(match.group(2))
    return 1 <= first <= 12 and 1 <= second <= 12 and first != second


def parse_date_text(text: str, day_first: bool) -> datetime.date | None:
    """Parse a date string in supported numeric or named-month formats."""
    cleaned = " ".join(text.strip().split())
    numeric_formats = DAY_FIRST_FORMATS if day_first else MONTH_FIRST_FORMATS
    for date_format in (*numeric_formats, *UNAMBIGUOUS_FORMATS):
        try:
            return datetime.datetime.strptime(cleaned, date_format).date()
        except ValueError:
            continue
    return None


def _match_label_date(
    full_text: str, label: str, day_first: bool
) -> LabeledDate | None:
    """Find a date immediately following a specific label in the text."""
    pattern = rf"\b{re.escape(label)}\b\s*:?\s*({DATE_TOKEN_PATTERN})"
    for match in re.finditer(pattern, full_text, flags=re.IGNORECASE):
        matched_text = match.group(1)
        parsed = parse_date_text(matched_text, day_first=day_first)
        if parsed is not None:
            return LabeledDate(
                value=parsed,
                label=label,
                is_ambiguous=is_ambiguous_numeric_date(matched_text),
            )
    return None


def find_report_date(page_texts: list[str], day_first: bool) -> LabeledDate | None:
    """Return the highest-priority labeled date found across all pages."""
    combined_text = "\n".join(page_texts)
    for label in DATE_LABEL_PRIORITY:
        labeled_date = _match_label_date(combined_text, label, day_first)
        if labeled_date is not None:
            return labeled_date
    return None


def find_lab_name(page_texts: list[str]) -> str | None:
    """Return the first header line on page 1 containing a lab-related keyword."""
    if not page_texts:
        return None
    non_empty_lines = [
        line.strip() for line in page_texts[0].splitlines() if line.strip()
    ]
    keyword_pattern = re.compile(
        r"\b(?:" + "|".join(LAB_NAME_KEYWORDS) + r")\b",
        flags=re.IGNORECASE,
    )
    for line in non_empty_lines[:MAX_HEADER_LINES]:
        if keyword_pattern.search(line):
            return line
    return None


def get_trusted_report_date(metadata: ReportMetadata) -> datetime.date | None:
    """Return report_date only when it exists and is unambiguous."""
    if metadata.report_date is None or metadata.report_date.is_ambiguous:
        return None
    return metadata.report_date.value
