"""Deterministic validator comparing extracted narrative claims to context facts."""

import datetime
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from agents.explanation_schemas import (
    ExplanationResponse,
    ProfileSummaryContext,
    ReportExplanationContext,
    TestExplanationContext,
    TransitionContext,
)
from agents.narrative_claim_extractor import extract_finding_claims
from agents.narrative_claim_schemas import (
    ClaimCategory,
    DateClaim,
    FindingClaims,
    NumericClaim,
    NumericKind,
    PersistenceClaim,
    RangeConsistencyClaim,
    ReferenceRangeClaim,
    SafetyLanguageClaim,
    StatusClaim,
    TrendClaim,
    UnitClaim,
)
from agents.narrative_validation_schemas import (
    FindingValidationResult,
    IssueSeverity,
    NarrativeValidationResult,
    ValidationIssue,
    ValidationStatus,
    WarningCategory,
)
from services.range_parser import parse_reference_range
from services.result_schemas import ParsedRange, RangeType, ResultStatus
from services.test_catalog import normalize_unit_key

# Float-subtraction artifacts (e.g., 11.5 - 11.2 = 0.3000000000000007) use 1e-6.
EXACT_FLOAT_TOLERANCE = Decimal("0.000001")
# Percentages are commonly rounded to 1 decimal place in prose (e.g., 17.4%).
PERCENT_TOLERANCE = Decimal("0.1")


@dataclass(frozen=True)
class TestAllowedFacts:
    """Authoritative facts scoped strictly to a single test_id."""

    test_id: str
    display_name: str
    measurement_values: list[Decimal]
    absolute_changes: list[Decimal]
    percent_changes: list[Decimal]
    count_values: list[Decimal]
    allowed_units: set[str]
    allowed_dates: set[datetime.date]
    allowed_ranges: list[ParsedRange]
    any_range_differs: bool
    has_missing_or_unparseable_range: bool
    allowed_statuses: set[ResultStatus]
    transitions: list[TransitionContext]
    profile: ProfileSummaryContext | None


def _to_decimal(value: float | int | None) -> Decimal | None:
    """Convert a numeric value to Decimal safely, or return None."""
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _build_allowed_facts(test_ctx: TestExplanationContext) -> TestAllowedFacts:
    """Construct authoritative facts strictly from one TestExplanationContext."""
    measurements: list[Decimal] = []
    abs_changes: list[Decimal] = []
    pct_changes: list[Decimal] = []
    counts: list[Decimal] = []
    units: set[str] = set()
    dates: set[datetime.date] = set()
    ranges: list[ParsedRange] = []
    statuses: set[ResultStatus] = set()

    for obs in test_ctx.observations:
        for num in (obs.value, obs.value_canonical):
            dec = _to_decimal(num)
            if dec is not None:
                measurements.append(dec)
        for u in (obs.unit, obs.unit_normalized):
            if u and normalize_unit_key(u):
                units.add(normalize_unit_key(u))
        dates.add(obs.report_date)
        ranges.append(parse_reference_range(obs.ref_original_text))
        statuses.add(obs.status)

    for tr in test_ctx.transitions:
        for num in (tr.previous_value_canonical, tr.current_value_canonical):
            dec = _to_decimal(num)
            if dec is not None:
                measurements.append(dec)
        if (dec := _to_decimal(tr.absolute_change)) is not None:
            abs_changes.append(dec)
        if (dec := _to_decimal(tr.percent_change)) is not None:
            pct_changes.append(dec)
        dates.add(tr.previous_date)
        dates.add(tr.current_date)
        statuses.add(tr.previous_status)
        statuses.add(tr.current_status)

    if test_ctx.profile is not None:
        for cnt in (
            test_ctx.profile.times_seen,
            test_ctx.profile.times_abnormal,
            test_ctx.profile.streak_length,
        ):
            counts.append(Decimal(cnt))
        statuses.add(test_ctx.profile.current_status)

    return TestAllowedFacts(
        test_id=test_ctx.test_id,
        display_name=test_ctx.display_name,
        measurement_values=measurements,
        absolute_changes=abs_changes,
        percent_changes=pct_changes,
        count_values=counts,
        allowed_units=units,
        allowed_dates=dates,
        allowed_ranges=ranges,
        any_range_differs=any(tr.range_differs for tr in test_ctx.transitions),
        has_missing_or_unparseable_range=any(
            r.range_type in (RangeType.MISSING, RangeType.UNPARSEABLE) for r in ranges
        ),
        allowed_statuses=statuses,
        transitions=test_ctx.transitions,
        profile=test_ctx.profile,
    )


def _matches_decimal(
    target: Decimal, candidates: list[Decimal], tolerance: Decimal
) -> bool:
    """Return True if target is within tolerance of any candidate Decimal."""
    return any(abs(target - cand) <= tolerance for cand in candidates)


def _classify_warning_category(
    category: str, severity: IssueSeverity, message: str
) -> WarningCategory:
    msg_low = message.lower()
    if category == ClaimCategory.SAFETY_LANGUAGE:
        return WarningCategory.UNSUPPORTED_MEDICAL_CLAIM
    if category == ClaimCategory.UNIT:
        return WarningCategory.UNIT_MISMATCH
    if category in {ClaimCategory.REFERENCE_RANGE, ClaimCategory.RANGE_CONSISTENCY}:
        return WarningCategory.REFERENCE_RANGE_MISMATCH
    if category in {ClaimCategory.TREND, ClaimCategory.PERSISTENCE} or "change" in msg_low:
        return WarningCategory.HISTORICAL_COMPARISON_MISMATCH
    if "ambiguous" in msg_low or severity == IssueSeverity.WARN:
        return WarningCategory.AMBIGUOUS_VALUE
    if "unknown" in msg_low or "missing" in msg_low or "not provided" in msg_low:
        return WarningCategory.MISSING_CONTEXT
    if "belongs to" in msg_low or "unknown test" in msg_low:
        return WarningCategory.TEST_IDENTITY_MISMATCH
    return WarningCategory.FACT_MISMATCH


def _issue(
    test_id: str,
    severity: IssueSeverity,
    category: str,
    matched_text: str,
    message: str,
) -> ValidationIssue:
    """Create a ValidationIssue setting requires_retry for BLOCK issues."""
    return ValidationIssue(
        test_id=test_id,
        severity=severity,
        category=category,
        warning_category=_classify_warning_category(category, severity, message),
        matched_text=matched_text,
        message=message,
        requires_retry=severity == IssueSeverity.BLOCK,
    )


def _find_other_test_with_number(
    target: Decimal,
    kind: NumericKind,
    current_id: str,
    all_facts: dict[str, TestAllowedFacts],
) -> str | None:
    """Return another test's display_name if target appears in that test's facts."""
    tol = PERCENT_TOLERANCE if kind == NumericKind.PERCENTAGE else EXACT_FLOAT_TOLERANCE
    for tid, facts in all_facts.items():
        if tid == current_id:
            continue
        pool = (
            facts.percent_changes
            if kind == NumericKind.PERCENTAGE
            else facts.absolute_changes
            if kind == NumericKind.ABSOLUTE_CHANGE
            else facts.measurement_values
        )
        if _matches_decimal(target, pool, tol):
            return facts.display_name
    return None


def _validate_numeric(
    claim: NumericClaim,
    facts: TestAllowedFacts,
    all_facts: dict[str, TestAllowedFacts],
) -> ValidationIssue | None:
    """Validate a NumericClaim strictly against its own test's facts."""
    dec = _to_decimal(claim.value)
    if dec is None:
        return _issue(
            facts.test_id,
            IssueSeverity.WARN,
            ClaimCategory.NUMERIC,
            claim.matched_text,
            "Could not parse numeric claim cleanly.",
        )

    if claim.kind == NumericKind.PERCENTAGE:
        if _matches_decimal(dec, facts.percent_changes, PERCENT_TOLERANCE):
            return None
        if (
            not claim.has_change_cue
            and "%" in facts.allowed_units
            and _matches_decimal(dec, facts.measurement_values, PERCENT_TOLERANCE)
        ):
            return None
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.NUMERIC,
            claim.matched_text,
            f"Percentage {claim.matched_text} does not match any computed change for {facts.display_name}.",
        )

    if claim.kind == NumericKind.ABSOLUTE_CHANGE:
        if _matches_decimal(dec, facts.absolute_changes, EXACT_FLOAT_TOLERANCE):
            return None
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.NUMERIC,
            claim.matched_text,
            f"Change {claim.matched_text} does not match any computed change for {facts.display_name}.",
        )

    if claim.kind == NumericKind.COUNT_OR_OTHER:
        if _matches_decimal(dec, facts.count_values, Decimal("0")):
            return None
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.NUMERIC,
            claim.matched_text,
            f"Count {claim.matched_text} does not match profile counts for {facts.display_name}.",
        )

    if _matches_decimal(dec, facts.measurement_values, EXACT_FLOAT_TOLERANCE):
        return None
    snippet_lower = claim.context_snippet.lower()
    if any(
        cue in snippet_lower
        for cue in ("limit", "threshold", "cutoff", "reference", "upper", "lower")
    ):
        ref_bounds = [
            b
            for pr in facts.allowed_ranges
            for b in (_to_decimal(pr.low), _to_decimal(pr.high))
            if b is not None
        ]
        if _matches_decimal(dec, ref_bounds, EXACT_FLOAT_TOLERANCE):
            return None
    if claim.is_ambiguous:
        return _issue(
            facts.test_id,
            IssueSeverity.WARN,
            ClaimCategory.NUMERIC,
            claim.matched_text,
            f"Ambiguous number {claim.matched_text} is not verified for {facts.display_name}.",
        )

    other = _find_other_test_with_number(dec, claim.kind, facts.test_id, all_facts)
    hint = f" (it belongs to {other})" if other else ""
    return _issue(
        facts.test_id,
        IssueSeverity.BLOCK,
        ClaimCategory.NUMERIC,
        claim.matched_text,
        f"Value {claim.matched_text} is not in {facts.display_name} facts{hint}. Use only facts for {facts.display_name}.",
    )


def _validate_unit(claim: UnitClaim, facts: TestAllowedFacts) -> ValidationIssue | None:
    """Validate a UnitClaim against normalized units for this test."""
    norm = claim.unit_normalized or normalize_unit_key(claim.unit_text)
    if norm and norm in facts.allowed_units:
        return None
    return _issue(
        facts.test_id,
        IssueSeverity.BLOCK,
        ClaimCategory.UNIT,
        claim.matched_text,
        f"Unit '{claim.unit_text}' does not match any unit recorded for {facts.display_name}.",
    )


def _validate_date(claim: DateClaim, facts: TestAllowedFacts) -> ValidationIssue | None:
    """Validate a DateClaim against report dates for this test."""
    if claim.is_ambiguous or claim.parsed_date is None:
        return _issue(
            facts.test_id,
            IssueSeverity.WARN,
            ClaimCategory.DATE,
            claim.matched_text,
            f"Date '{claim.matched_text}' is ambiguous and cannot be verified.",
        )
    if claim.parsed_date in facts.allowed_dates:
        return None
    return _issue(
        facts.test_id,
        IssueSeverity.BLOCK,
        ClaimCategory.DATE,
        claim.matched_text,
        f"Date {claim.parsed_date.isoformat()} does not match any report date for {facts.display_name}.",
    )


def _range_matches(claim: ReferenceRangeClaim, allowed: ParsedRange) -> bool:
    """Return True if a ReferenceRangeClaim matches a stored ParsedRange."""
    if claim.range_type != allowed.range_type:
        return False
    low_ok = _to_decimal(claim.low) == _to_decimal(allowed.low)
    high_ok = _to_decimal(claim.high) == _to_decimal(allowed.high)
    return low_ok and high_ok


def _validate_range(
    claim: ReferenceRangeClaim, facts: TestAllowedFacts
) -> ValidationIssue | None:
    """Validate a ReferenceRangeClaim against historical ranges for this test."""
    if claim.is_boundary_comparison and claim.low is None and claim.high is None:
        return None
    if claim.range_type in (RangeType.MISSING, RangeType.UNPARSEABLE):
        return _issue(
            facts.test_id,
            IssueSeverity.WARN,
            ClaimCategory.REFERENCE_RANGE,
            claim.matched_text,
            f"Reference range wording '{claim.matched_text}' could not be parsed cleanly.",
        )

    usable_ranges = [
        r
        for r in facts.allowed_ranges
        if r.range_type not in (RangeType.MISSING, RangeType.UNPARSEABLE)
    ]
    if not usable_ranges:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.REFERENCE_RANGE,
            claim.matched_text,
            f"No valid reference range exists for {facts.display_name}; cannot state '{claim.matched_text}'.",
        )
    if any(_range_matches(claim, r) for r in usable_ranges):
        return None
    return _issue(
        facts.test_id,
        IssueSeverity.BLOCK,
        ClaimCategory.REFERENCE_RANGE,
        claim.matched_text,
        f"Reference range '{claim.matched_text}' does not match any stored range for {facts.display_name}.",
    )


def _validate_status(
    claim: StatusClaim, facts: TestAllowedFacts
) -> ValidationIssue | None:
    """Validate a StatusClaim against stored statuses for this test."""
    if claim.normalized_status is None:
        return _issue(
            facts.test_id,
            IssueSeverity.WARN,
            ClaimCategory.STATUS,
            claim.matched_text,
            f"Status term '{claim.matched_text}' is ambiguous.",
        )
    if (
        ResultStatus.UNKNOWN in facts.allowed_statuses
        and len(facts.allowed_statuses) == 1
    ):
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.STATUS,
            claim.matched_text,
            f"Stored status for {facts.display_name} is UNKNOWN and cannot be described as {claim.normalized_status.value}.",
        )
    if claim.normalized_status in facts.allowed_statuses:
        return None
    return _issue(
        facts.test_id,
        IssueSeverity.BLOCK,
        ClaimCategory.STATUS,
        claim.matched_text,
        f"Status '{claim.matched_text}' ({claim.normalized_status.value}) is not supported for {facts.display_name}.",
    )


def _select_transitions_for_trend(
    claim: TrendClaim, facts: TestAllowedFacts
) -> tuple[list[TransitionContext], bool]:
    """Bind a TrendClaim to transitions matching its sentence dates or months."""
    if claim.sentence_dates:
        if len(claim.sentence_dates) >= 2:
            d_min = min(claim.sentence_dates)
            d_max = max(claim.sentence_dates)
            matched = [
                t
                for t in facts.transitions
                if t.previous_date >= d_min and t.current_date <= d_max
            ]
            return matched, True
        target_date = claim.sentence_dates[0]
        return [t for t in facts.transitions if t.current_date == target_date], True

    if claim.sentence_months:
        if len(claim.sentence_months) >= 2:
            m1, m2 = claim.sentence_months[0], claim.sentence_months[-1]
            matched = [
                t
                for t in facts.transitions
                if (t.previous_date.month == m1 and t.current_date.month == m2)
                or (
                    m1 < m2
                    and m1 <= t.previous_date.month
                    and t.current_date.month <= m2
                )
            ]
            return matched, True
        target_month = claim.sentence_months[0]
        return [
            t for t in facts.transitions if t.current_date.month == target_month
        ], True

    return facts.transitions, False


def _transition_supports_trend(
    transition: TransitionContext, trend: str | None
) -> bool:
    """Return True if a single TransitionContext supports the normalized trend."""
    if trend == "increased":
        return transition.absolute_change is not None and transition.absolute_change > 0
    if trend == "decreased":
        return transition.absolute_change is not None and transition.absolute_change < 0
    if trend in ("returned_to_normal", "improved"):
        return transition.label == "returned_to_normal"
    if trend == "remained_abnormal":
        return transition.label == "remained_abnormal"
    if trend == "worsened":
        return transition.label in ("newly_abnormal", "abnormal_status_changed")
    return False


def _validate_trend(
    claim: TrendClaim, facts: TestAllowedFacts
) -> ValidationIssue | None:
    """Validate a TrendClaim against the bound transition(s) or conservative rules."""
    trend = claim.normalized_trend
    if trend == "stable":
        return _issue(
            facts.test_id,
            IssueSeverity.WARN,
            ClaimCategory.TREND,
            claim.matched_text,
            "Stability is not an authoritative Phase 4 label; use supplied transition labels.",
        )
    if not facts.transitions:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.TREND,
            claim.matched_text,
            f"No longitudinal transitions exist for {facts.display_name} to support '{claim.matched_text}'.",
        )

    selected, is_date_bound = _select_transitions_for_trend(claim, facts)
    if is_date_bound and not selected:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.TREND,
            claim.matched_text,
            f"No transition for {facts.display_name} matches the dates in '{claim.matched_text}'.",
        )

    if trend == "remained_abnormal":
        if is_date_bound:
            ok = all(_transition_supports_trend(t, trend) for t in selected)
        else:
            ok = facts.profile is not None and facts.profile.streak_length > 1
        if ok:
            return None
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.TREND,
            claim.matched_text,
            f"Persistent abnormal trend '{claim.matched_text}' is not supported by consecutive observations for {facts.display_name}.",
        )

    if trend == "returned_to_normal":
        if selected[-1].label == "returned_to_normal":
            return None
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.TREND,
            claim.matched_text,
            f"Trend '{claim.matched_text}' is not supported by the target observation sequence for {facts.display_name}.",
        )

    matches = [_transition_supports_trend(t, trend) for t in selected]
    if all(matches):
        return None
    if not any(matches):
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.TREND,
            claim.matched_text,
            f"Trend '{claim.matched_text}' is not supported by the bound transition(s) for {facts.display_name}.",
        )
    return _issue(
        facts.test_id,
        IssueSeverity.WARN,
        ClaimCategory.TREND,
        claim.matched_text,
        f"Trend '{claim.matched_text}' is ambiguous because historical transitions for {facts.display_name} conflict; specify dates.",
    )


def _validate_range_consistency(
    claim: RangeConsistencyClaim, facts: TestAllowedFacts
) -> ValidationIssue | None:
    """Validate claims about whether historical reference ranges changed over time."""
    if not facts.transitions:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.RANGE_CONSISTENCY,
            claim.matched_text,
            f"Only one observation exists for {facts.display_name}; cannot assert '{claim.matched_text}'.",
        )
    if facts.has_missing_or_unparseable_range and not facts.any_range_differs:
        return _issue(
            facts.test_id,
            IssueSeverity.WARN,
            ClaimCategory.RANGE_CONSISTENCY,
            claim.matched_text,
            f"Some historical ranges for {facts.display_name} are missing or unparseable; '{claim.matched_text}' cannot be confirmed.",
        )
    if claim.claims_unchanged and facts.any_range_differs:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.RANGE_CONSISTENCY,
            claim.matched_text,
            f"Narrative claims reference ranges were unchanged for {facts.display_name}, but historical ranges differed.",
        )
    if not claim.claims_unchanged and not facts.any_range_differs:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.RANGE_CONSISTENCY,
            claim.matched_text,
            f"Narrative claims reference ranges differed for {facts.display_name}, but historical ranges were identical.",
        )
    return None


def _validate_persistence(
    claim: PersistenceClaim, facts: TestAllowedFacts
) -> ValidationIssue | None:
    """Validate a PersistenceClaim against stored profile and transitions."""
    profile = facts.profile
    if profile is None:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.PERSISTENCE,
            claim.matched_text,
            f"No longitudinal profile exists for {facts.display_name} to support '{claim.matched_text}'.",
        )
    if claim.mentioned_count is not None:
        is_consecutive = "consecutive" in claim.matched_text.lower()
        allowed = (
            [profile.streak_length]
            if is_consecutive
            else [profile.times_abnormal, profile.times_seen]
        )
        if claim.mentioned_count not in allowed:
            return _issue(
                facts.test_id,
                IssueSeverity.BLOCK,
                ClaimCategory.PERSISTENCE,
                claim.matched_text,
                f"Count in '{claim.matched_text}' does not match stored profile for {facts.display_name}.",
            )
    if (
        claim.persistence_kind == "persistence"
        and profile.times_abnormal <= 1
        and profile.streak_length <= 1
    ):
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.PERSISTENCE,
            claim.matched_text,
            f"Persistent abnormality '{claim.matched_text}' is not supported for {facts.display_name}.",
        )
    if claim.persistence_kind == "isolation" and profile.times_abnormal > 1:
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.PERSISTENCE,
            claim.matched_text,
            f"Isolation claim '{claim.matched_text}' contradicts {profile.times_abnormal} abnormal results.",
        )
    if claim.persistence_kind == "resolution" and not any(
        t.label == "returned_to_normal" for t in facts.transitions
    ):
        return _issue(
            facts.test_id,
            IssueSeverity.BLOCK,
            ClaimCategory.PERSISTENCE,
            claim.matched_text,
            f"Resolution claim '{claim.matched_text}' is not supported by transitions.",
        )
    return None


def _validate_safety(claim: SafetyLanguageClaim) -> ValidationIssue:
    """Flag diagnostic, medication, supplement, or treatment language as BLOCK."""
    severity = IssueSeverity.WARN if claim.is_ambiguous else IssueSeverity.BLOCK
    return _issue(
        claim.test_id,
        severity,
        ClaimCategory.SAFETY_LANGUAGE,
        claim.matched_text,
        f"Prohibited {claim.safety_category} language detected: '{claim.matched_text}'.",
    )


def _validate_finding_claims(
    claims: FindingClaims,
    facts: TestAllowedFacts,
    all_facts: dict[str, TestAllowedFacts],
) -> FindingValidationResult:
    """Validate all extracted claims for a single finding."""
    issues: list[ValidationIssue] = []
    for c in claims.numeric_claims:
        if (issue := _validate_numeric(c, facts, all_facts)) is not None:
            issues.append(issue)
    for c in claims.unit_claims:
        is_pct_suffix = (
            c.unit_normalized == "%"
            and bool(facts.percent_changes)
            and any(
                n.kind == NumericKind.PERCENTAGE and n.end_offset == c.end_offset
                for n in claims.numeric_claims
            )
        )
        if is_pct_suffix:
            continue
        if (issue := _validate_unit(c, facts)) is not None:
            issues.append(issue)
    for c in claims.date_claims:
        if (issue := _validate_date(c, facts)) is not None:
            issues.append(issue)
    for c in claims.reference_range_claims:
        if (issue := _validate_range(c, facts)) is not None:
            issues.append(issue)
    for c in claims.status_claims:
        if (issue := _validate_status(c, facts)) is not None:
            issues.append(issue)
    for c in claims.trend_claims:
        if (issue := _validate_trend(c, facts)) is not None:
            issues.append(issue)
    for c in claims.persistence_claims:
        if (issue := _validate_persistence(c, facts)) is not None:
            issues.append(issue)
    for c in claims.range_consistency_claims:
        if (issue := _validate_range_consistency(c, facts)) is not None:
            issues.append(issue)
    for c in claims.safety_claims:
        issues.append(_validate_safety(c))

    has_block = any(i.severity == IssueSeverity.BLOCK for i in issues)
    has_warn = any(i.severity == IssueSeverity.WARN for i in issues)
    status = (
        ValidationStatus.INVALID
        if has_block
        else ValidationStatus.VALID_WITH_WARNINGS
        if has_warn
        else ValidationStatus.VALID
    )
    feedback = [i.message for i in issues if i.severity == IssueSeverity.BLOCK]
    return FindingValidationResult(
        test_id=facts.test_id,
        status=status,
        issues=issues,
        retry_feedback=feedback,
    )


def _check_response_structure(
    response: ExplanationResponse,
    all_facts: dict[str, TestAllowedFacts],
) -> list[ValidationIssue]:
    """Check for missing, duplicate, or unexpected test_ids in ExplanationResponse."""
    issues: list[ValidationIssue] = []
    seen: set[str] = set()
    for finding in response.findings:
        if finding.test_id in seen:
            issues.append(
                _issue(
                    finding.test_id,
                    IssueSeverity.BLOCK,
                    "STRUCTURE",
                    finding.test_id,
                    f"Duplicate finding for test_id '{finding.test_id}'.",
                )
            )
        elif finding.test_id not in all_facts:
            issues.append(
                _issue(
                    finding.test_id,
                    IssueSeverity.BLOCK,
                    "STRUCTURE",
                    finding.test_id,
                    f"Unexpected test_id '{finding.test_id}' not in context.",
                )
            )
        seen.add(finding.test_id)

    for tid in all_facts:
        if tid not in seen:
            issues.append(
                _issue(
                    tid,
                    IssueSeverity.BLOCK,
                    "STRUCTURE",
                    tid,
                    f"Missing finding for expected test_id '{tid}'.",
                )
            )
    return issues


def validate_explanation_claims(
    response: ExplanationResponse,
    context: ReportExplanationContext,
) -> NarrativeValidationResult:
    """Deterministically validate an ExplanationResponse against ReportExplanationContext."""
    all_facts = {t.test_id: _build_allowed_facts(t) for t in context.tests}
    structural_issues = _check_response_structure(response, all_facts)

    finding_results: list[FindingValidationResult] = []
    all_issues: list[ValidationIssue] = list(structural_issues)
    seen_valid_ids: set[str] = set()

    for finding in response.findings:
        if finding.test_id not in all_facts or finding.test_id in seen_valid_ids:
            continue
        seen_valid_ids.add(finding.test_id)
        claims = extract_finding_claims(finding)
        result = _validate_finding_claims(claims, all_facts[finding.test_id], all_facts)
        finding_results.append(result)
        all_issues.extend(result.issues)

    has_block = any(i.severity == IssueSeverity.BLOCK for i in all_issues)
    has_warn = any(i.severity == IssueSeverity.WARN for i in all_issues)
    status = (
        ValidationStatus.INVALID
        if has_block
        else ValidationStatus.VALID_WITH_WARNINGS
        if has_warn
        else ValidationStatus.VALID
    )
    feedback = [i.message for i in all_issues if i.severity == IssueSeverity.BLOCK]
    return NarrativeValidationResult(
        status=status,
        is_valid=not has_block,
        requires_retry=has_block,
        finding_results=finding_results,
        issues=all_issues,
        retry_feedback=feedback,
    )
