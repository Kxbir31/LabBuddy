"""Parser for printed lab reference ranges."""

import re

from services.result_schemas import ParsedRange, RangeType

MISSING_TOKENS = frozenset({"", "-", "--", "na", "n/a"})
INCLUSIVE_OPERATORS = frozenset({"<=", ">=", "≤", "≥", "upto", "up to"})

# Trailing unit tokens (e.g., "U/L", "10³/µL", "x10^9/L", "/cumm") are ignored.
TRAILING_UNIT = (
    r"(?:\s+(?:10[\^*⁰¹²³⁴⁵⁶⁷⁸⁹]|x10|/|%|µ|μ|[A-Za-z])[A-Za-z0-9/^.*%µμ⁰¹²³⁴⁵⁶⁷⁸⁹-]*)?"
)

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

UPPER_ONLY_PATTERN = re.compile(
    rf"""
    ^\s*
    (?P<op><=|>=|<|>|≤|≥|up\s*to|upto|less\s+than|below)  # upper-bound operator
    \s*
    (?P<high>[+-]?\d+(?:\.\d+)?)                          # upper numeric bound
    {TRAILING_UNIT}                                       # optional trailing unit
    \s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)

LOWER_ONLY_PATTERN = re.compile(
    rf"""
    ^\s*
    (?P<op>>=|<=|>|<|≥|≤|greater\s+than|above|more\s+than)  # lower-bound operator
    \s*
    (?P<low>[+-]?\d+(?:\.\d+)?)                              # lower numeric bound
    {TRAILING_UNIT}                                          # optional trailing unit
    \s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)


def _is_inclusive_operator(operator_text: str) -> bool:
    """Return True when the bound operator includes the boundary value."""
    normalized = " ".join(operator_text.lower().split())
    return normalized in INCLUSIVE_OPERATORS


def _parse_two_sided(collapsed: str, original_text: str) -> ParsedRange | None:
    """Try parsing a two-sided range; return None if pattern does not match."""
    match = TWO_SIDED_PATTERN.match(collapsed)
    if match is None:
        return None
    low = float(match.group("low"))
    high = float(match.group("high"))
    if low > high:
        return ParsedRange(
            range_type=RangeType.UNPARSEABLE, original_text=original_text
        )
    return ParsedRange(
        low=low, high=high, range_type=RangeType.TWO_SIDED, original_text=original_text
    )


def _parse_one_sided(collapsed: str, original_text: str) -> ParsedRange | None:
    """Try parsing an upper-only or lower-only range."""
    upper = UPPER_ONLY_PATTERN.match(collapsed)
    if upper is not None and upper.group("op") not in (">", ">=", "≥"):
        return ParsedRange(
            high=float(upper.group("high")),
            high_inclusive=_is_inclusive_operator(upper.group("op")),
            range_type=RangeType.UPPER_ONLY,
            original_text=original_text,
        )

    lower = LOWER_ONLY_PATTERN.match(collapsed)
    if lower is not None and lower.group("op") not in ("<", "<=", "≤"):
        return ParsedRange(
            low=float(lower.group("low")),
            low_inclusive=_is_inclusive_operator(lower.group("op")),
            range_type=RangeType.LOWER_ONLY,
            original_text=original_text,
        )
    return None


def parse_reference_range(range_text: str) -> ParsedRange:
    """Parse a printed reference range into bounds while preserving original_text."""
    collapsed = " ".join(range_text.strip().split())
    if collapsed.lower() in MISSING_TOKENS:
        return ParsedRange(range_type=RangeType.MISSING, original_text=range_text)

    two_sided = _parse_two_sided(collapsed, range_text)
    if two_sided is not None:
        return two_sided

    one_sided = _parse_one_sided(collapsed, range_text)
    if one_sided is not None:
        return one_sided

    return ParsedRange(range_type=RangeType.UNPARSEABLE, original_text=range_text)
