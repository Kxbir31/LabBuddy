"""Parser for printed lab reference ranges."""

import re

from services.result_schemas import ParsedRange, RangeType

MISSING_TOKENS = frozenset({"", "-", "--", "na", "n/a"})

# Trailing unit tokens (e.g., "U/L", "mg/dL", "%") are ignored at the end of a range.
TRAILING_UNIT = r"(?:\s+[A-Za-zµμ%][A-Za-z0-9/^.%µμ*-]*)?"

TWO_SIDED_PATTERN = re.compile(
    rf"""
    ^\s*
    (?P<low>[+-]?\d+(?:\.\d+)?)       # lower numeric bound
    \s*(?:-|–|—|\bto\b)\s*            # hyphen, en-dash, em-dash, or 'to'
    (?P<high>[+-]?\d+(?:\.\d+)?)      # upper numeric bound
    {TRAILING_UNIT}                   # optional trailing unit
    \s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)

# "<" and "<=" are treated identically because classification treats bounds as inclusive.
UPPER_ONLY_PATTERN = re.compile(
    rf"""
    ^\s*
    (?:<=|<|≤|up\s*to|upto|less\s+than|below)  # upper-bound operator or phrase
    \s*
    (?P<high>[+-]?\d+(?:\.\d+)?)               # upper numeric bound
    {TRAILING_UNIT}                            # optional trailing unit
    \s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)

LOWER_ONLY_PATTERN = re.compile(
    rf"""
    ^\s*
    (?:>=|>|≥|greater\s+than|above|more\s+than)  # lower-bound operator or phrase
    \s*
    (?P<low>[+-]?\d+(?:\.\d+)?)                  # lower numeric bound
    {TRAILING_UNIT}                              # optional trailing unit
    \s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)


def parse_reference_range(range_text: str) -> ParsedRange:
    """Parse a printed reference range into bounds while preserving original_text."""
    collapsed = " ".join(range_text.strip().split())
    if collapsed.lower() in MISSING_TOKENS:
        return ParsedRange(range_type=RangeType.MISSING, original_text=range_text)

    two_sided = TWO_SIDED_PATTERN.match(collapsed)
    if two_sided is not None:
        low = float(two_sided.group("low"))
        high = float(two_sided.group("high"))
        if low > high:
            return ParsedRange(range_type=RangeType.UNPARSEABLE, original_text=range_text)
        return ParsedRange(
            low=low, high=high, range_type=RangeType.TWO_SIDED, original_text=range_text
        )

    upper_only = UPPER_ONLY_PATTERN.match(collapsed)
    if upper_only is not None:
        return ParsedRange(
            high=float(upper_only.group("high")),
            range_type=RangeType.UPPER_ONLY,
            original_text=range_text,
        )

    lower_only = LOWER_ONLY_PATTERN.match(collapsed)
    if lower_only is not None:
        return ParsedRange(
            low=float(lower_only.group("low")),
            range_type=RangeType.LOWER_ONLY,
            original_text=range_text,
        )

    return ParsedRange(range_type=RangeType.UNPARSEABLE, original_text=range_text)
