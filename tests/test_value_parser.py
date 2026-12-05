"""Tests for services.value_parser."""

import pytest

from services.result_schemas import REASON_QUALIFIED_VALUE, REASON_VALUE_NOT_NUMERIC
from services.value_parser import parse_result_value


@pytest.mark.parametrize(
    ("raw_text", "expected_number", "expected_reason"),
    [
        ("11.2", 11.2, None),
        ("1,250", 1250.0, None),
        (" 14 ", 14.0, None),
        ("<0.5", None, REASON_QUALIFIED_VALUE),
        (">100", None, REASON_QUALIFIED_VALUE),
        ("<= 2.0", None, REASON_QUALIFIED_VALUE),
        ("\u2265 10", None, REASON_QUALIFIED_VALUE),
        ("Negative", None, REASON_VALUE_NOT_NUMERIC),
        ("Positive", None, REASON_VALUE_NOT_NUMERIC),
        ("Reactive", None, REASON_VALUE_NOT_NUMERIC),
        ("--", None, REASON_VALUE_NOT_NUMERIC),
        ("", None, REASON_VALUE_NOT_NUMERIC),
    ],
)
def test_parse_result_value_cases(
    raw_text: str, expected_number: float | None, expected_reason: str | None
) -> None:
    """Numeric, qualified, qualitative, and empty values parse as expected."""
    result = parse_result_value(raw_text)
    assert result.number == expected_number
    assert result.reason == expected_reason
