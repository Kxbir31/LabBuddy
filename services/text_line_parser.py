"""Stage 1 fallback extractor for borderless reports aligned with spaces."""

import re

from services.result_schemas import ExtractionMethod, RawResultCandidate, SourceInfo

TEXT_LINE_PATTERN = re.compile(
    r"""
    ^\s*
    (?P<name>[A-Za-z][A-Za-z0-9\s()/%.,+-]*?)   # leading test name
    \s+                                          # whitespace before the numeric value
    (?P<value>(?:<=|>=|<|>|≤|≥)?\s*              # optional qualifier symbol
        [+-]?\d[\d,]*(?:\.\d+)?)(?=\s|$)         # standalone result number
    (?:\s+(?P<flag>HH|LL|High|Low|Critical|Panic|H|L)\b)?  # optional lab flag
    (?:\s+(?P<unit>(?:10[\^*⁰¹²³⁴⁵⁶⁷⁸⁹]|x10|/|%|µ|μ|[A-Za-z])[^\s]*))?  # optional unit
    (?:\s+(?P<range>.+?))?                       # remaining text as reference range
    \s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)


def _has_digit(text: str) -> bool:
    """Return True if the line contains at least one digit."""
    return any(char.isdigit() for char in text)


def lines_to_candidates(
    page_text: str, page_number: int
) -> tuple[list[RawResultCandidate], list[SourceInfo]]:
    """Parse space-aligned text lines on a page into candidates and unparsed lines."""
    candidates: list[RawResultCandidate] = []
    unparsed: list[SourceInfo] = []

    for line_number, raw_line in enumerate(page_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped or not _has_digit(stripped):
            continue

        source = SourceInfo(
            page_number=page_number,
            position=line_number,
            method=ExtractionMethod.TEXT_LINE,
            raw_text=stripped,
        )
        match = TEXT_LINE_PATTERN.match(raw_line)
        if match is None:
            unparsed.append(source)
            continue

        candidates.append(
            RawResultCandidate(
                name_text=" ".join(match.group("name").split()),
                value_text=" ".join(match.group("value").split()),
                unit_text=(match.group("unit") or "").strip(),
                range_text=(match.group("range") or "").strip(),
                flag_text=(match.group("flag") or "").strip(),
                source=source,
            )
        )

    return candidates, unparsed
