"""Tests for services.text_line_parser."""

from services.text_line_parser import lines_to_candidates


def test_lines_to_candidates_with_and_without_flag() -> None:
    """Space-aligned lines parse with optional flag, unit, and range."""
    text = (
        "Patient Report\n"
        "Haemoglobin            11.2   L   g/dL     13.0 - 17.0\n"
        "Total Cholesterol      182        mg/dL    < 200\n"
    )
    candidates, unparsed = lines_to_candidates(text, page_number=1)
    assert unparsed == []
    assert len(candidates) == 2
    assert candidates[0].name_text == "Haemoglobin"
    assert candidates[0].value_text == "11.2"
    assert candidates[0].flag_text == "L"
    assert candidates[0].unit_text == "g/dL"
    assert candidates[0].range_text == "13.0 - 17.0"
    assert candidates[1].flag_text == ""
    assert candidates[1].range_text == "< 200"


def test_lines_to_candidates_sends_unmatched_digit_lines_to_unparsed() -> None:
    """Lines without digits are skipped; unmatched digit lines go to unparsed."""
    text = (
        "Summary Notes Only\n"
        "12345 Unparseable Line Format\n"
    )
    candidates, unparsed = lines_to_candidates(text, page_number=1)
    assert candidates == []
    assert len(unparsed) == 1
    assert unparsed[0].position == 2
    assert unparsed[0].raw_text == "12345 Unparseable Line Format"


def test_lines_to_candidates_parses_superscript_unit() -> None:
    """Text-line parser preserves units starting with 10³/µL."""
    text = "WBC Count              7.5        10\u00b3/\u00b5L   4.0 - 11.0\n"
    candidates, unparsed = lines_to_candidates(text, page_number=1)
    assert unparsed == []
    assert len(candidates) == 1
    assert candidates[0].unit_text == "10\u00b3/\u00b5L"
    assert candidates[0].range_text == "4.0 - 11.0"
