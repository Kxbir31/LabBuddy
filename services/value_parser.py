"""Parser for numeric and qualified lab result values."""

import re

from pydantic import BaseModel

from services.result_schemas import REASON_QUALIFIED_VALUE, REASON_VALUE_NOT_NUMERIC

QUALIFIED_PREFIX_PATTERN = re.compile(r"^(?:<=|>=|<|>|≤|≥)\s*\d")
PLAIN_NUMBER_PATTERN = re.compile(r"^[+-]?(?:\d+(?:\.\d+)?|\.\d+)$")


class ValueParseResult(BaseModel):
    """Outcome of parsing a raw result value string."""

    number: float | None
    reason: str | None = None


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
