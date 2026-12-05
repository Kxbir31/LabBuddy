"""Top-level report parsing pipeline combining table and text-line extraction."""

import logging

from services.coverage_check import find_possibly_missed_tests
from services.result_schemas import (
    REASON_CONFLICTING_DUPLICATE,
    ParseOutcome,
    ParseStatus,
    ParsedResult,
    RawResultCandidate,
    SourceInfo,
)
from services.result_validator import build_parsed_result
from services.schemas import IngestedReport, RawTableRow
from services.table_row_parser import rows_to_candidates
from services.test_catalog import CatalogEntry, load_catalog
from services.text_line_parser import lines_to_candidates

logger = logging.getLogger(__name__)


def _extract_page_candidates(
    page_number: int, page_text: str, page_rows: list[RawTableRow]
) -> tuple[list[RawResultCandidate], list[SourceInfo]]:
    """Extract candidates from table rows on a page, falling back to text lines."""
    candidates, unparsed = rows_to_candidates(page_rows)
    if candidates:
        return candidates, unparsed

    logger.info(
        "Page %d produced 0 table candidates; using text-line fallback.",
        page_number,
    )
    return lines_to_candidates(page_text, page_number)


def _mark_conflicting_duplicate(result: ParsedResult) -> ParsedResult:
    """Return a copy of result flagged as a conflicting duplicate."""
    reasons = list(result.review_reasons)
    if REASON_CONFLICTING_DUPLICATE not in reasons:
        reasons.append(REASON_CONFLICTING_DUPLICATE)
    return result.model_copy(
        update={
            "parse_status": ParseStatus.NEEDS_REVIEW,
            "review_reasons": reasons,
        }
    )


def _deduplicate_group(group: list[ParsedResult]) -> list[ParsedResult]:
    """Collapse identical duplicates or flag conflicting ones for a test_id."""
    if len(group) == 1:
        return group

    signatures = {
        (item.value, item.unit, item.reference.original_text) for item in group
    }
    if len(signatures) == 1:
        logger.info("Collapsed identical duplicate for test_id=%s", group[0].test_id)
        return [group[0]]

    return [_mark_conflicting_duplicate(item) for item in group]


def _resolve_duplicates(results: list[ParsedResult]) -> list[ParsedResult]:
    """Deduplicate results sharing a test_id within a single report."""
    grouped: dict[str, list[ParsedResult]] = {}
    for result in results:
        if result.test_id is not None:
            grouped.setdefault(result.test_id, []).append(result)

    resolved: list[ParsedResult] = []
    emitted_ids: set[str] = set()
    for result in results:
        if result.test_id is None:
            resolved.append(result)
            continue
        if result.test_id in emitted_ids:
            continue
        emitted_ids.add(result.test_id)
        resolved.extend(_deduplicate_group(grouped[result.test_id]))
    return resolved


def parse_report(
    ingested: IngestedReport, catalog: list[CatalogEntry] | None = None
) -> ParseOutcome:
    """Extract, interpret, validate, and deduplicate all results in a report."""
    active_catalog = catalog if catalog is not None else load_catalog()
    all_candidates: list[RawResultCandidate] = []
    all_unparsed: list[SourceInfo] = []

    for page_number, page_text in enumerate(ingested.page_texts, start=1):
        page_rows = [
            row for row in ingested.raw_rows if row.page_number == page_number
        ]
        candidates, unparsed = _extract_page_candidates(
            page_number, page_text, page_rows
        )
        all_candidates.extend(candidates)
        all_unparsed.extend(unparsed)

    parsed_results = [
        build_parsed_result(candidate, active_catalog) for candidate in all_candidates
    ]
    resolved_results = _resolve_duplicates(parsed_results)
    missed_hints = find_possibly_missed_tests(
        ingested.page_texts, resolved_results, active_catalog
    )
    return ParseOutcome(
        results=resolved_results,
        unparsed_rows=all_unparsed,
        possibly_missed_tests=missed_hints,
    )
