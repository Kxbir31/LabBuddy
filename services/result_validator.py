"""Stage 2 validation, catalog mapping, and review-reason collection."""

from services.classifier import classify_value, flag_to_status, is_critical_flag
from services.range_parser import parse_reference_range
from services.result_schemas import (
    REASON_AMBIGUOUS_TEST_NAME,
    REASON_IMPLAUSIBLE_VALUE,
    REASON_LAB_FLAG_DISAGREES,
    REASON_MISSING_RANGE,
    REASON_MISSING_UNIT,
    REASON_QUALIFIED_VALUE,
    REASON_UNIT_NOT_RECOGNIZED,
    REASON_UNMAPPED_TEST_NAME,
    REASON_UNPARSEABLE_RANGE,
    REASON_VALUE_NOT_NUMERIC,
    ParsedRange,
    ParsedResult,
    ParseStatus,
    RangeType,
    RawResultCandidate,
    ResultStatus,
)
from services.test_catalog import (
    CatalogEntry,
    UnitMatch,
    find_catalog_matches,
    match_unit,
)
from services.value_parser import ValueParseResult, parse_result_value

USABLE_RANGE_TYPES = frozenset(
    {RangeType.TWO_SIDED, RangeType.UPPER_ONLY, RangeType.LOWER_ONLY}
)


def _check_catalog_match(matches: list[CatalogEntry]) -> str | None:
    """Return a reason code if the test name did not map uniquely."""
    if not matches:
        return REASON_UNMAPPED_TEST_NAME
    if len(matches) > 1:
        return REASON_AMBIGUOUS_TEST_NAME
    return None


def _check_unit(
    unit_text: str, entry: CatalogEntry | None, unit_match: UnitMatch | None
) -> str | None:
    """Return a reason code if the unit is missing or unrecognized for the test."""
    if not unit_text.strip():
        return REASON_MISSING_UNIT
    if entry is not None and unit_match is None:
        return REASON_UNIT_NOT_RECOGNIZED
    return None


def _check_range(parsed_range: ParsedRange) -> str | None:
    """Return a reason code if the reference range is missing or unparseable."""
    if parsed_range.range_type == RangeType.MISSING:
        return REASON_MISSING_RANGE
    if parsed_range.range_type == RangeType.UNPARSEABLE:
        return REASON_UNPARSEABLE_RANGE
    return None


def _check_plausibility(
    value_canonical: float | None, entry: CatalogEntry | None
) -> str | None:
    """Return a reason code if the canonical number falls outside sanity bounds."""
    if value_canonical is None or entry is None:
        return None
    if value_canonical < entry.plausible_min or value_canonical > entry.plausible_max:
        return REASON_IMPLAUSIBLE_VALUE
    return None


def _check_flag_agreement(
    flag_text: str, status: ResultStatus, parsed_range: ParsedRange
) -> str | None:
    """Return a reason code if a printed lab flag disagrees with computed status."""
    if parsed_range.range_type not in USABLE_RANGE_TYPES:
        return None
    flag_status = flag_to_status(flag_text)
    if flag_status is None or status == ResultStatus.UNKNOWN:
        return None
    if flag_status != status:
        return REASON_LAB_FLAG_DISAGREES
    return None


def _scale_optional(number: float | None, unit_match: UnitMatch | None) -> float | None:
    """Convert a parsed number using canonical = (original * factor) + offset_value."""
    if number is None or unit_match is None:
        return None
    return round((number * unit_match.factor) + unit_match.offset_value, 10)


def _compute_status(value: float | None, parsed_range: ParsedRange) -> ResultStatus:
    """Classify printed value against printed range when both are usable."""
    if value is not None and parsed_range.range_type in USABLE_RANGE_TYPES:
        return classify_value(value, parsed_range)
    return ResultStatus.UNKNOWN


def _collect_reasons(
    candidate: RawResultCandidate,
    value_result: ValueParseResult,
    matches: list[CatalogEntry],
    entry: CatalogEntry | None,
    unit_match: UnitMatch | None,
    value_canonical: float | None,
    parsed_range: ParsedRange,
    status: ResultStatus,
) -> list[str]:
    """Run all validation checks and return non-empty reason codes."""
    checks = [
        _check_catalog_match(matches),
        value_result.reason,
        _check_unit(candidate.unit_text, entry, unit_match),
        _check_range(parsed_range),
        _check_plausibility(value_canonical, entry),
        _check_flag_agreement(candidate.flag_text, status, parsed_range),
    ]
    return [reason for reason in checks if reason is not None]


def build_parsed_result(
    candidate: RawResultCandidate, catalog: list[CatalogEntry]
) -> ParsedResult:
    """Interpret, classify, and validate one raw result candidate."""
    value_result = parse_result_value(candidate.value_text)
    matches = find_catalog_matches(candidate.name_text, candidate.unit_text, catalog)
    matched_entry = matches[0] if len(matches) == 1 else None
    parsed_range = parse_reference_range(candidate.range_text)
    unit_match = (
        match_unit(candidate.unit_text, matched_entry) if matched_entry else None
    )

    value_canonical = _scale_optional(value_result.number, unit_match)
    ref_low_canonical = _scale_optional(parsed_range.low, unit_match)
    ref_high_canonical = _scale_optional(parsed_range.high, unit_match)
    status = _compute_status(value_result.number, parsed_range)
    reasons = _collect_reasons(
        candidate,
        value_result,
        matches,
        matched_entry,
        unit_match,
        value_canonical,
        parsed_range,
        status,
    )

    return ParsedResult(
        original_name=candidate.name_text,
        test_id=matched_entry.test_id if matched_entry else None,
        canonical_name=matched_entry.canonical_name if matched_entry else None,
        value=value_result.number,
        value_text=candidate.value_text,
        unit=candidate.unit_text,
        unit_normalized=unit_match.canonical_unit if unit_match else None,
        value_canonical=value_canonical,
        reference=parsed_range,
        ref_low_canonical=ref_low_canonical,
        ref_high_canonical=ref_high_canonical,
        status=status,
        lab_flag=candidate.flag_text,
        is_lab_critical=is_critical_flag(candidate.flag_text),
        parse_status=ParseStatus.VERIFIED if not reasons else ParseStatus.NEEDS_REVIEW,
        review_reasons=reasons,
        source=candidate.source,
    )


NON_MAPPING_PRESERVED_REASONS = frozenset(
    {
        REASON_VALUE_NOT_NUMERIC,
        REASON_QUALIFIED_VALUE,
        "conflicting_duplicate",
    }
)


def revalidate_with_confirmed_parameter(
    *,
    value: float | None,
    unit_text: str,
    parsed_range: ParsedRange,
    status: ResultStatus,
    lab_flag: str,
    existing_reasons: list[str],
    entry: CatalogEntry,
) -> tuple[str | None, float | None, float | None, float | None, list[str], ParseStatus]:
    """Recalculate canonical values and validation reasons for a confirmed parameter."""
    unit_match = match_unit(unit_text, entry)
    value_canonical = _scale_optional(value, unit_match)
    ref_low_canonical = _scale_optional(parsed_range.low, unit_match)
    ref_high_canonical = _scale_optional(parsed_range.high, unit_match)

    reasons: list[str] = [
        r for r in existing_reasons if r in NON_MAPPING_PRESERVED_REASONS
    ]
    for check_reason in (
        _check_unit(unit_text, entry, unit_match),
        _check_range(parsed_range),
        _check_plausibility(value_canonical, entry),
        _check_flag_agreement(lab_flag, status, parsed_range),
    ):
        if check_reason is not None and check_reason not in reasons:
            reasons.append(check_reason)

    parse_status = ParseStatus.VERIFIED if not reasons else ParseStatus.NEEDS_REVIEW
    return (
        unit_match.canonical_unit if unit_match else None,
        value_canonical,
        ref_low_canonical,
        ref_high_canonical,
        reasons,
        parse_status,
    )
