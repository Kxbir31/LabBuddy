"""Safety-net scan for catalog test names in page text missing from results."""

import re

from services.result_schemas import MissedTestHint, ParsedResult
from services.test_catalog import CatalogEntry, normalize_test_name


def _group_entries_by_alias(
    catalog: list[CatalogEntry],
) -> list[tuple[str, list[str]]]:
    """Group catalog test_ids by normalized alias, ordered longest alias first."""
    alias_to_ids: dict[str, list[str]] = {}
    for entry in catalog:
        for raw_alias in entry.aliases:
            normalized = normalize_test_name(raw_alias)
            if not normalized:
                continue
            ids = alias_to_ids.setdefault(normalized, [])
            if entry.test_id not in ids:
                ids.append(entry.test_id)

    return sorted(
        alias_to_ids.items(),
        key=lambda item: len(item[0]),
        reverse=True,
    )


def _overlaps_claimed(
    start: int, end: int, claimed_ranges: list[tuple[int, int]]
) -> bool:
    """Return True if [start, end) overlaps any previously claimed span."""
    return any(
        start < claimed_end and end > claimed_start
        for claimed_start, claimed_end in claimed_ranges
    )


def _scan_page_for_hints(
    page_number: int,
    normalized_page: str,
    alias_groups: list[tuple[str, list[str]]],
    found_test_ids: set[str],
) -> list[MissedTestHint]:
    """Find unrepresented catalog aliases on a single normalized page."""
    hints: list[MissedTestHint] = []
    claimed_ranges: list[tuple[int, int]] = []

    for alias, candidate_ids in alias_groups:
        pattern = re.compile(rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])")
        unclaimed_match = None
        for match in pattern.finditer(normalized_page):
            if not _overlaps_claimed(match.start(), match.end(), claimed_ranges):
                unclaimed_match = match
                claimed_ranges.append((match.start(), match.end()))

        if unclaimed_match is None:
            continue
        if any(test_id in found_test_ids for test_id in candidate_ids):
            continue

        hints.append(
            MissedTestHint(
                page_number=page_number,
                matched_alias=alias,
                candidate_test_ids=candidate_ids,
            )
        )

    return hints


def find_possibly_missed_tests(
    page_texts: list[str],
    results: list[ParsedResult],
    catalog: list[CatalogEntry],
) -> list[MissedTestHint]:
    """Identify catalog aliases mentioned in page text with no parsed result."""
    found_test_ids = {
        result.test_id for result in results if result.test_id is not None
    }
    alias_groups = _group_entries_by_alias(catalog)
    hints: list[MissedTestHint] = []

    for page_number, page_text in enumerate(page_texts, start=1):
        normalized_page = normalize_test_name(page_text)
        hints.extend(
            _scan_page_for_hints(
                page_number, normalized_page, alias_groups, found_test_ids
            )
        )

    return hints
