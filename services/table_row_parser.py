"""Stage 1 extractor turning raw PDF table rows into RawResultCandidates."""

from services.result_schemas import ExtractionMethod, RawResultCandidate, SourceInfo
from services.schemas import RawTableRow
from services.value_parser import split_value_and_flag

DEFAULT_FOUR_COLUMN_MAP = {"name": 0, "value": 1, "unit": 2, "range": 3}

HEADER_KEYWORDS = {
    "name": ("test", "investigation", "parameter"),
    "value": ("result", "value", "observed"),
    "unit": ("unit",),
    "range": ("reference", "range", "normal"),
    "flag": ("flag", "status"),
}

MIN_UNPARSED_NON_EMPTY_CELLS = 3


def _collapse_cells(cells: list[str]) -> list[str]:
    """Collapse internal line breaks and extra whitespace in every cell."""
    return [" ".join(cell.split()) for cell in cells]


def _has_any_digit(cells: list[str]) -> bool:
    """Return True if at least one character in any cell is a digit."""
    return any(char.isdigit() for cell in cells for char in cell)


def find_column_map(cells: list[str]) -> dict[str, int] | None:
    """Detect a table header row and return its role-to-column-index map."""
    column_map: dict[str, int] = {}
    for index, cell in enumerate(cells):
        lowered = " ".join(cell.lower().split())
        for role, keywords in HEADER_KEYWORDS.items():
            if role not in column_map and any(kw in lowered for kw in keywords):
                column_map[role] = index
                break
    if "name" in column_map and "value" in column_map:
        return column_map
    return None


def _build_source(row: RawTableRow, cells: list[str]) -> SourceInfo:
    """Create a SourceInfo record for a raw table row."""
    return SourceInfo(
        page_number=row.page_number,
        position=row.row_index,
        method=ExtractionMethod.TABLE,
        raw_text=" | ".join(cells),
    )


def _cell_at(cells: list[str], column_map: dict[str, int], role: str) -> str:
    """Return the cell text for role, or an empty string if absent."""
    index = column_map.get(role)
    if index is None or index >= len(cells):
        return ""
    return cells[index]


def _row_to_candidate(
    row: RawTableRow, cells: list[str], column_map: dict[str, int]
) -> RawResultCandidate | None:
    """Map a data row to a RawResultCandidate using column_map."""
    name_text = _cell_at(cells, column_map, "name")
    value_text = _cell_at(cells, column_map, "value")
    if not name_text or not value_text:
        return None

    flag_text = _cell_at(cells, column_map, "flag")
    if not flag_text:
        value_text, flag_text = split_value_and_flag(value_text)

    return RawResultCandidate(
        name_text=name_text,
        value_text=value_text,
        unit_text=_cell_at(cells, column_map, "unit"),
        range_text=_cell_at(cells, column_map, "range"),
        flag_text=flag_text,
        source=_build_source(row, cells),
    )


def _resolve_active_map(
    cells: list[str], column_map: dict[str, int] | None
) -> dict[str, int] | None:
    """Return the column map for a row, falling back to default 4-column order."""
    if column_map is not None:
        return column_map
    if len(cells) == 4:
        return DEFAULT_FOUR_COLUMN_MAP
    return None


def rows_to_candidates(
    rows: list[RawTableRow],
) -> tuple[list[RawResultCandidate], list[SourceInfo]]:
    """Convert raw table rows into candidates and unparsed data rows."""
    candidates: list[RawResultCandidate] = []
    unparsed: list[SourceInfo] = []
    current_page: int | None = None
    column_map: dict[str, int] | None = None

    for row in rows:
        if row.page_number != current_page:
            current_page = row.page_number
            column_map = None
        cells = _collapse_cells(row.cells)
        detected_map = find_column_map(cells)
        if detected_map is not None:
            column_map = detected_map
            continue

        non_empty_count = sum(1 for cell in cells if cell)
        if non_empty_count <= 1 or not _has_any_digit(cells):
            continue
        active_map = _resolve_active_map(cells, column_map)
        candidate = _row_to_candidate(row, cells, active_map) if active_map else None
        if candidate is not None:
            candidates.append(candidate)
        elif non_empty_count >= MIN_UNPARSED_NON_EMPTY_CELLS:
            unparsed.append(_build_source(row, cells))

    return candidates, unparsed
