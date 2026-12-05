"""Parser for numeric and qualified lab result values."""

import re

from pydantic import BaseModel

from services.result_schemas import REASON_QUALIFIED_VALUE, REASON_VALUE_NOT_NUMERIC

QUALIFIED_PREFIX_PATTERN = re.compile(r"^(?:<=|>=|<|>|≤|≥)\s*\d")
PLAIN_NUMBER_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")

TRAILING_FLAG_PATTERN = re.compile(
    r"""
    ^\s*
    (?P<value>[+-]?\d[\d,]*(?:\.\d+)?)          # numeric value
    \s*\(?\s*                                   # optional space or opening paren
    (?P<flag>HH|LL|High|Low|H|L)                # supported flag token
    \s*\)?\s*$                                  # optional closing paren
    """,
    re.VERBOSE | re.IGNORECASE,
)

LEADING_FLAG_PATTERN = re.compile(
    r"""
    ^\s*
    (?P<flag>HH|LL|High|Low|H|L)                # leading flag token
    \s+                                         # required whitespace separator
    (?P<value>[+-]?\d[\d,]*(?:\.\d+)?)          # numeric value
    \s*$
    """,
    re.VERBOSE | re.IGNORECASE,
)


class ValueParseResult(BaseModel):
    """Outcome of parsing a raw result value string."""

    number: float | None
    reason: str | None = None


def split_value_and_flag(value_text: str) -> tuple[str, str]:
    """Separate an inline flag (e.g. '11.2 L' or 'H 11.2') from a value cell."""
    trailing = TRAILING_FLAG_PATTERN.match(value_text)
    if trailing is not None:
        return trailing.group("value").strip(), trailing.group("flag").strip()

    leading = LEADING_FLAG_PATTERN.match(value_text)
    if leading is not None:
        return leading.group("value").strip(), leading.group("flag").strip()

    return value_text, ""


def parse_result_value(value_text: str) -> ValueParseResult:
    """Parse a printed result value into a float or a review reason."""
    cleaned = value_text.strip()
    if not cleaned:
        return ValueParseResult(number=None, reason=REASON_VALUE_NOT_NUMERIC)

    no_commas = cleaned.replace(",", "")
    if QUALIFIED_PREFIX_PATTERN.match(no_commas):
        return ValueParseResult(number=None, reason=REASON_QUALIFIED_VALUE)

    if PLAIN_NUMBER_PATTERN.match(no_commas):
        return ValueParseResult(number=float(no_commas), reason=None)

    return ValueParseResult(number=None, reason=REASON_VALUE_NOT_NUMERIC)
