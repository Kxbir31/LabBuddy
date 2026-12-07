"""Tests for services.table_row_parser."""

from services.schemas import RawTableRow
from services.table_row_parser import find_column_map, rows_to_candidates


def test_find_column_map_detects_headers_and_rejects_non_headers() -> None:
    """Header rows with name and value keywords map columns; others return None."""
    assert find_column_map(["Test", "Result", "Flag", "Unit", "Reference"]) == {
        "name": 0,
        "value": 1,
        "flag": 2,
        "unit": 3,
        "range": 4,
    }
    assert find_column_map(["Hemoglobin", "14.2", "g/dL", "13-17"]) is None


def test_rows_to_candidates_tracks_column_order_and_resets_per_page() -> None:
    """Column map updates per header and resets at page boundaries."""
    rows = [
        RawTableRow(
            page_number=1, row_index=1, cells=["Parameter", "Unit", "Observed", "Range"]
        ),
        RawTableRow(
            page_number=1, row_index=2, cells=["COMPLETE BLOOD COUNT", "", "", ""]
        ),
        RawTableRow(
            page_number=1, row_index=3, cells=["Hemoglobin", "g/dL", "14.2", "13-17"]
        ),
        RawTableRow(
            page_number=2,
            row_index=1,
            cells=["Fasting Glucose", "95", "mg/dL", "70-100"],
        ),
    ]
    candidates, unparsed = rows_to_candidates(rows)
    assert unparsed == []
    assert len(candidates) == 2
    assert candidates[0].name_text == "Hemoglobin"
    assert candidates[0].value_text == "14.2"
    assert candidates[0].unit_text == "g/dL"
    assert candidates[1].name_text == "Fasting Glucose"
    assert candidates[1].value_text == "95"
    assert candidates[1].unit_text == "mg/dL"


def test_rows_to_candidates_sends_unmappable_data_row_to_unparsed() -> None:
    """Rows with digits and >=3 non-empty cells that lack a map go to unparsed."""
    rows = [
        RawTableRow(page_number=1, row_index=1, cells=["Note: fasting sample", "", ""]),
        RawTableRow(page_number=1, row_index=2, cells=["Hemoglobin", "14.2", "g/dL"]),
    ]
    candidates, unparsed = rows_to_candidates(rows)
    assert candidates == []
    assert len(unparsed) == 1
    assert unparsed[0].position == 2
    assert unparsed[0].raw_text == "Hemoglobin | 14.2 | g/dL"


def test_rows_to_candidates_inline_flag_and_separate_flag_cell() -> None:
    """Inline flag splits when flag cell is empty, but separate flag cell wins."""
    rows = [
        RawTableRow(
            page_number=1,
            row_index=1,
            cells=["Test", "Result", "Flag", "Unit", "Range"],
        ),
        RawTableRow(
            page_number=1, row_index=2, cells=["Hb", "11.2 L", "", "g/dL", "13-17"]
        ),
        RawTableRow(
            page_number=1, row_index=3, cells=["Hb", "11.2 L", "H", "g/dL", "13-17"]
        ),
    ]
    candidates, _ = rows_to_candidates(rows)
    assert candidates[0].value_text == "11.2"
    assert candidates[0].flag_text == "L"
    assert candidates[1].flag_text == "H"
