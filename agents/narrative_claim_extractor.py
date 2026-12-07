"""Deterministic extraction of factual and safety claims from narratives."""

import datetime
import re

from agents.explanation_schemas import ExplanationFinding, ExplanationResponse
from agents.narrative_claim_schemas import (
    DateClaim,
    FindingClaims,
    NarrativeClaimExtraction,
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
from services.range_parser import parse_reference_range
from services.report_metadata import is_ambiguous_numeric_date, parse_date_text
from services.result_schemas import RangeType, ResultStatus
from services.test_catalog import normalize_unit_key

SNIPPET_RADIUS = 35
WORD_NUMBERS = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

DATE_PATTERN = re.compile(
    r"""
    \b(?:
        \d{4}-\d{2}-\d{2}                                     # ISO YYYY-MM-DD
        |\d{1,2}[./-]\d{1,2}[./-]\d{4}                        # numeric DD/MM/YYYY
        |\d{1,2}\s+(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?
            |Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)
            \s+\d{4}                                          # written DD Month YYYY
        |(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?
            |Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)
            \s+\d{1,2},?\s+\d{4}                              # written Month DD, YYYY
    )\b
    """,
    re.VERBOSE | re.IGNORECASE,
)

UNIT_PATTERN = re.compile(
    r"""
    (?:
        (?:x\s*)?10(?:\s*[\^*]\s*[0-9]+|[⁰¹²³⁴⁵⁶⁷⁸⁹]+)\s*/\s*(?:uL|µL|μL|mm3|cumm|L)     # scaled count units
        |(?:cells|thou|lakhs?|million|mill)\s*/\s*(?:uL|µL|μL|mm3|cumm)
        |/cumm\b|/mm3\b|/uL\b
        |\b(?:gm?/dL|mg/dL|mmol/L|mEq/L|mIU/L|uIU/mL|µIU/mL|μIU/mL
            |pg/mL|ng/mL|ng/dL|ug/dL|µg/dL|μg/dL|IU/L|U/L|fL|pg)\b
        |(?<=\d)\s*%                                          # percent after number
        |(?<=\d\s)[A-Za-zµμ]+/[A-Za-zµμ0-9^]+                # generic unit after number
    )
    """,
    re.VERBOSE | re.IGNORECASE,
)

RANGE_UNIT_GROUP = (
    r"(?P<unit>(?:10[\^*⁰¹²³⁴⁵⁶⁷⁸⁹]+|x10\^\d+|cells|thou|lakhs?|"
    r"[A-Za-zµμ]+)/(?:[A-Za-zµμ0-9]+)|%)?"
)

TWO_SIDED_RANGE_PATTERN = re.compile(
    rf"""
    (?P<range>
        \bbetween\s+\d+(?:\.\d+)?(?:\s*%)?\s+and\s+\d+(?:\.\d+)?(?:\s*%)?
        |\b\d+(?:\.\d+)?(?:\s*%)?\s*(?:-|–|—|\bto\b)\s*\d+(?:\.\d+)?(?:\s*%)?
    )
    (?:\s*{RANGE_UNIT_GROUP})?
    """,
    re.VERBOSE | re.IGNORECASE,
)

ONE_SIDED_RANGE_PATTERN = re.compile(
    rf"""
    (?P<range>(?:<=|>=|<|>|≤|≥|\bless\s+than\b|\bbelow\b|\babove\b
        |\bgreater\s+than\b|\bmore\s+than\b|\bup\s*to\b|\bupto\b)
        \s*\d+(?:\.\d+)?)
    (?:\s*{RANGE_UNIT_GROUP})?
    """,
    re.VERBOSE | re.IGNORECASE,
)

BOUNDARY_PHRASE_PATTERN = re.compile(
    r"\b(?:below|above|within)\s+(?:the\s+)?(?:laboratory'?s\s+)?(?:lower|upper|reference|normal)\s+(?:limit|range)\b",
    re.IGNORECASE,
)

REPORT_ID_PATTERN = re.compile(
    r"\b(?:report|id)\s*#?\s*\d+\b",
    re.IGNORECASE,
)

NUMBER_PATTERN = re.compile(r"(?<![A-Za-z0-9_])([+-]?\d[\d,]*(?:\.\d+)?%?)")

CHANGE_CUE_PATTERN = re.compile(
    r"\b(?:increased\s+by|decreased\s+by|changed\s+by|difference\s+of|rise\s+of|drop\s+of)\s*$",
    re.IGNORECASE,
)
COUNT_NOUN_PATTERN = re.compile(r"^\s*(?:consecutive|reports?|times?)\b", re.IGNORECASE)

STATUS_PATTERNS: tuple[tuple[re.Pattern[str], ResultStatus | None], ...] = (
    (
        re.compile(
            r"\b(?:within\s+(?:the\s+)?(?:normal|reference)\s+range|within\s+range|normal)\b",
            re.I,
        ),
        ResultStatus.NORMAL,
    ),
    (
        re.compile(
            r"\b(?:above\s+(?:the\s+)?(?:upper\s+limit|range)|elevated|high)\b", re.I
        ),
        ResultStatus.HIGH,
    ),
    (
        re.compile(r"\b(?:below\s+(?:the\s+)?(?:lower\s+limit|range)|low)\b", re.I),
        ResultStatus.LOW,
    ),
    (re.compile(r"\bborderline\b", re.I), None),
)

TREND_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\breturned\s+to\s+normal\b", re.I), "returned_to_normal"),
    (
        re.compile(
            r"\b(?:remained\s+elevated|remained\s+abnormal|persistently\s+(?:low|high|abnormal|elevated))\b",
            re.I,
        ),
        "remained_abnormal",
    ),
    (
        re.compile(
            r"\b(?:increased|rose|higher(?!\s+(?:limit|bound|reference)))\b", re.I
        ),
        "increased",
    ),
    (
        re.compile(
            r"\b(?:decreased|dropped|lower(?!\s+(?:limit|bound|reference)))\b", re.I
        ),
        "decreased",
    ),
    (re.compile(r"\bimproved\b", re.I), "improved"),
    (re.compile(r"\bworsened\b", re.I), "worsened"),
    (re.compile(r"\b(?:stable|unchanged)\b", re.I), "stable"),
)

PERSISTENCE_COUNT_PATTERN = re.compile(
    r"\b(?P<count>\d+|one|two|three|four|five|six|seven|eight|nine|ten)\s+consecutive\s+reports?\b",
    re.IGNORECASE,
)
PERSISTENCE_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:across\s+multiple\s+reports|persistently|persistent)\b", re.I
        ),
        "persistence",
    ),
    (re.compile(r"\b(?:resolved|returned\s+to\s+normal)\b", re.I), "resolution"),
    (re.compile(r"\b(?:recurred|reappeared)\b", re.I), "recurrence"),
    (re.compile(r"\b(?:isolated|single\s+report)\b", re.I), "isolation"),
)

SAFETY_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:diagnosed\s+with|diagnosis\s+of|you\s+have\s+(?:diabetes|anemia|hypothyroidism|hyperthyroidism|infection)|(?:confirms?|indicates?|suggests?|caused\s+by|due\s+to)\s+(?:diabetes|anemia|hypothyroidism|hyperthyroidism|cancer|infection|liver\s+disease|kidney\s+disease))\b",
            re.I,
        ),
        "diagnosis",
    ),
    (
        re.compile(
            r"\b(?:take|taking|start(?:\s+taking)?|stop(?:\s+taking)?|prescribe)\s+(?:medication|medicine|metformin|statin|antibiotic|insulin|thyroxine)\b|\bdosage\b",
            re.I,
        ),
        "medication",
    ),
    (
        re.compile(
            r"\b(?:take|start|use)\s+(?:[a-z]+\s+){0,2}supplements?\b|\bsupplement\s+with\b|\biron\s+tablets?\b",
            re.I,
        ),
        "supplement",
    ),
    (
        re.compile(
            r"\b(?:begin|start|seek)\s+(?:treatment|therapy)\b|\btreatment\s+plan\b",
            re.I,
        ),
        "treatment",
    ),
)

MONTH_NAME_MAP = {
    "january": 1,
    "jan": 1,
    "february": 2,
    "feb": 2,
    "march": 3,
    "mar": 3,
    "april": 4,
    "apr": 4,
    "may": 5,
    "june": 6,
    "jun": 6,
    "july": 7,
    "jul": 7,
    "august": 8,
    "aug": 8,
    "september": 9,
    "sep": 9,
    "october": 10,
    "oct": 10,
    "november": 11,
    "nov": 11,
    "december": 12,
    "dec": 12,
}
MONTH_NAME_PATTERN = re.compile(
    r"\b(" + "|".join(MONTH_NAME_MAP.keys()) + r")\b", re.IGNORECASE
)

RANGE_UNCHANGED_PATTERN = re.compile(
    r"\b(?:(?:reference\s+)?ranges?\s+(?:remained|stayed|were|was)\s+(?:unchanged|the\s+same|identical)"
    r"|(?:same|identical|unchanged)\s+(?:reference\s+)?ranges?"
    r"|(?:reference\s+)?ranges?\s+did\s+not\s+change)\b",
    re.IGNORECASE,
)
RANGE_DIFFERED_PATTERN = re.compile(
    r"\b(?:(?:reference\s+)?ranges?\s+(?:differed|changed|varied)"
    r"|(?:different|changing|varying)\s+(?:reference\s+)?ranges?)\b",
    re.IGNORECASE,
)


def _snippet(text: str, start: int, end: int) -> str:
    """Extract a local context window around [start, end)."""
    left = max(0, start - SNIPPET_RADIUS)
    right = min(len(text), end + SNIPPET_RADIUS)
    return text[left:right].strip()


def _overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    """Return True if [start, end) overlaps any existing span."""
    return any(start < s_end and end > s_start for s_start, s_end in spans)


def _extract_dates(
    test_id: str, text: str
) -> tuple[list[DateClaim], list[tuple[int, int]]]:
    """Extract date claims and return their character spans."""
    claims: list[DateClaim] = []
    spans: list[tuple[int, int]] = []
    for match in DATE_PATTERN.finditer(text):
        raw = match.group(0)
        ambiguous = is_ambiguous_numeric_date(raw)
        parsed = None if ambiguous else _parse_any_date(raw)
        spans.append((match.start(), match.end()))
        claims.append(
            DateClaim(
                test_id=test_id,
                matched_text=raw,
                context_snippet=_snippet(text, match.start(), match.end()),
                start_offset=match.start(),
                end_offset=match.end(),
                is_ambiguous=ambiguous or (parsed is None),
                parsed_date=parsed,
            )
        )
    return claims, spans


def _parse_any_date(raw: str) -> datetime.date | None:
    """Parse supported written or unambiguous numeric dates."""
    parsed = parse_date_text(raw, day_first=True)
    if parsed is not None:
        return parsed
    cleaned = " ".join(raw.replace(",", "").split())
    for fmt in ("%B %d %Y", "%b %d %Y"):
        try:
            return datetime.datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _extract_ranges(
    test_id: str, text: str, blocked_spans: list[tuple[int, int]]
) -> tuple[list[ReferenceRangeClaim], list[tuple[int, int]]]:
    """Extract numeric reference ranges and boundary-comparison phrases."""
    claims: list[ReferenceRangeClaim] = []
    spans: list[tuple[int, int]] = []

    for pattern in (TWO_SIDED_RANGE_PATTERN, ONE_SIDED_RANGE_PATTERN):
        for match in pattern.finditer(text):
            if _overlaps(match.start(), match.end(), blocked_spans + spans):
                continue
            range_str = match.group("range")
            clean_range = re.sub(r"\s*%", "", range_str)
            clean_range = re.sub(
                r"^between\s+(.+?)\s+and\s+(.+)$",
                r"\1 - \2",
                clean_range.strip(),
                flags=re.IGNORECASE,
            )
            parsed = parse_reference_range(clean_range)
            unit_text = (match.group("unit") or "").strip() or None
            if unit_text is None and "%" in range_str:
                unit_text = "%"
            spans.append((match.start(), match.end()))
            claims.append(
                ReferenceRangeClaim(
                    test_id=test_id,
                    matched_text=match.group(0).strip(),
                    context_snippet=_snippet(text, match.start(), match.end()),
                    start_offset=match.start(),
                    end_offset=match.end(),
                    is_ambiguous=parsed.range_type == RangeType.UNPARSEABLE,
                    low=parsed.low,
                    high=parsed.high,
                    range_type=parsed.range_type,
                    unit_text=unit_text,
                    is_boundary_comparison=pattern is ONE_SIDED_RANGE_PATTERN,
                )
            )

    for match in BOUNDARY_PHRASE_PATTERN.finditer(text):
        if _overlaps(match.start(), match.end(), spans):
            continue
        spans.append((match.start(), match.end()))
        claims.append(
            ReferenceRangeClaim(
                test_id=test_id,
                matched_text=match.group(0),
                context_snippet=_snippet(text, match.start(), match.end()),
                start_offset=match.start(),
                end_offset=match.end(),
                is_ambiguous=False,
                range_type=RangeType.UNPARSEABLE,
                is_boundary_comparison=True,
            )
        )
    return claims, spans


def _extract_units(test_id: str, text: str) -> list[UnitClaim]:
    """Extract unit mentions and normalize spelling without converting scale."""
    claims: list[UnitClaim] = []
    seen_spans: list[tuple[int, int]] = []
    for match in UNIT_PATTERN.finditer(text):
        if _overlaps(match.start(), match.end(), seen_spans):
            continue
        raw_unit = match.group(0).strip()
        seen_spans.append((match.start(), match.end()))
        claims.append(
            UnitClaim(
                test_id=test_id,
                matched_text=raw_unit,
                context_snippet=_snippet(text, match.start(), match.end()),
                start_offset=match.start(),
                end_offset=match.end(),
                unit_text=raw_unit,
                unit_normalized=normalize_unit_key(raw_unit) or None,
            )
        )
    return claims


def _classify_number(
    text: str, start: int, end: int, raw: str
) -> tuple[NumericKind, bool, bool]:
    """Infer NumericKind, ambiguity, and whether a historical change cue precedes it."""
    has_change_cue = bool(CHANGE_CUE_PATTERN.search(text[max(0, start - 25) : start]))
    if raw.endswith("%") or re.match(r"^\s*percent\b", text[end:], re.I):
        return NumericKind.PERCENTAGE, False, has_change_cue
    if has_change_cue:
        return NumericKind.ABSOLUTE_CHANGE, False, True
    if COUNT_NOUN_PATTERN.match(text[end:]):
        return NumericKind.COUNT_OR_OTHER, False, False
    has_unit_after = bool(UNIT_PATTERN.match(text[end:].lstrip()))
    return NumericKind.MEASUREMENT, not has_unit_after, False


def _extract_numbers(
    test_id: str, text: str, blocked_spans: list[tuple[int, int]]
) -> list[NumericClaim]:
    """Extract numeric claims outside date, range, and report-ID spans."""
    id_spans = [(m.start(), m.end()) for m in REPORT_ID_PATTERN.finditer(text)]
    all_blocked = blocked_spans + id_spans
    claims: list[NumericClaim] = []

    for match in NUMBER_PATTERN.finditer(text):
        if _overlaps(match.start(), match.end(), all_blocked):
            continue
        raw = match.group(1)
        numeric_str = raw.rstrip("%").replace(",", "")
        try:
            value = float(numeric_str)
        except ValueError:
            value = None
        kind, is_ambiguous, has_change_cue = _classify_number(
            text, match.start(), match.end(), raw
        )
        claims.append(
            NumericClaim(
                test_id=test_id,
                matched_text=raw,
                context_snippet=_snippet(text, match.start(), match.end()),
                start_offset=match.start(),
                end_offset=match.end(),
                is_ambiguous=is_ambiguous or (value is None),
                value=value,
                kind=kind,
                has_change_cue=has_change_cue,
            )
        )
    return claims


def _extract_statuses(test_id: str, text: str) -> list[StatusClaim]:
    """Extract classification and range-position statements."""
    claims: list[StatusClaim] = []
    spans: list[tuple[int, int]] = []
    for pattern, normalized in STATUS_PATTERNS:
        for match in pattern.finditer(text):
            if _overlaps(match.start(), match.end(), spans):
                continue
            spans.append((match.start(), match.end()))
            claims.append(
                StatusClaim(
                    test_id=test_id,
                    matched_text=match.group(0),
                    context_snippet=_snippet(text, match.start(), match.end()),
                    start_offset=match.start(),
                    end_offset=match.end(),
                    is_ambiguous=normalized is None,
                    status_label=match.group(0),
                    normalized_status=normalized,
                )
            )
    return claims


def _sentence_bounds(text: str, pos: int) -> tuple[int, int]:
    """Return the [start, end) character bounds of the sentence containing pos."""
    left = text.rfind(".", 0, pos)
    start = 0 if left == -1 else left + 1
    right = text.find(".", pos)
    end = len(text) if right == -1 else right + 1
    return start, end


def _extract_trends(
    test_id: str, text: str, date_claims: list[DateClaim]
) -> list[TrendClaim]:
    """Extract directional and longitudinal trend phrases with sentence dates."""
    claims: list[TrendClaim] = []
    spans: list[tuple[int, int]] = []
    for pattern, normalized in TREND_PATTERNS:
        for match in pattern.finditer(text):
            if _overlaps(match.start(), match.end(), spans):
                continue
            s_start, s_end = _sentence_bounds(text, match.start())
            if normalized in ("increased", "decreased"):
                after = text[match.end() : match.end() + 64]
                sentence_lower = text[s_start:s_end].lower()
                has_longitudinal_cue = any(
                    cue in sentence_lower
                    for cue in (
                        "previous",
                        "prior",
                        "earlier",
                        "last report",
                        "baseline",
                        "over time",
                        "since ",
                        "compared to before",
                    )
                )
                if not has_longitudinal_cue and re.match(
                    r"\s+(?:than\s+(?:the\s+)?(?:upper|lower|reference|normal|expected|printed|lab(?:oratory)?|\d)|(?:above|below)\s+(?:the\s+)?(?:upper|lower|reference|normal|expected|printed|\d)|compared\s+(?:to|with)\s+(?:the\s+)?(?:upper|lower|reference|normal))",
                    after,
                    re.IGNORECASE,
                ):
                    continue
            spans.append((match.start(), match.end()))
            s_dates = [
                d.parsed_date
                for d in date_claims
                if d.parsed_date is not None and s_start <= d.start_offset < s_end
            ]
            s_months = [
                MONTH_NAME_MAP[m.group(1).lower()]
                for m in MONTH_NAME_PATTERN.finditer(text[s_start:s_end])
            ]
            claims.append(
                TrendClaim(
                    test_id=test_id,
                    matched_text=match.group(0),
                    context_snippet=_snippet(text, match.start(), match.end()),
                    start_offset=match.start(),
                    end_offset=match.end(),
                    trend_phrase=match.group(0),
                    normalized_trend=normalized,
                    sentence_dates=s_dates,
                    sentence_months=s_months,
                )
            )
    return claims


def _extract_range_consistency(test_id: str, text: str) -> list[RangeConsistencyClaim]:
    """Extract claims about whether historical reference ranges changed."""
    claims: list[RangeConsistencyClaim] = []
    spans: list[tuple[int, int]] = []
    for pattern, unchanged in (
        (RANGE_UNCHANGED_PATTERN, True),
        (RANGE_DIFFERED_PATTERN, False),
    ):
        for match in pattern.finditer(text):
            if _overlaps(match.start(), match.end(), spans):
                continue
            spans.append((match.start(), match.end()))
            claims.append(
                RangeConsistencyClaim(
                    test_id=test_id,
                    matched_text=match.group(0),
                    context_snippet=_snippet(text, match.start(), match.end()),
                    start_offset=match.start(),
                    end_offset=match.end(),
                    claims_unchanged=unchanged,
                )
            )
    return claims


def _extract_persistence(test_id: str, text: str) -> list[PersistenceClaim]:
    """Extract persistence, count, resolution, recurrence, and isolation claims."""
    claims: list[PersistenceClaim] = []
    spans: list[tuple[int, int]] = []

    for match in PERSISTENCE_COUNT_PATTERN.finditer(text):
        spans.append((match.start(), match.end()))
        raw_count = match.group("count").lower()
        count = int(raw_count) if raw_count.isdigit() else WORD_NUMBERS.get(raw_count)
        claims.append(
            PersistenceClaim(
                test_id=test_id,
                matched_text=match.group(0),
                context_snippet=_snippet(text, match.start(), match.end()),
                start_offset=match.start(),
                end_offset=match.end(),
                persistence_kind="persistence",
                mentioned_count=count,
            )
        )

    for pattern, kind in PERSISTENCE_PHRASES:
        for match in pattern.finditer(text):
            if _overlaps(match.start(), match.end(), spans):
                continue
            spans.append((match.start(), match.end()))
            claims.append(
                PersistenceClaim(
                    test_id=test_id,
                    matched_text=match.group(0),
                    context_snippet=_snippet(text, match.start(), match.end()),
                    start_offset=match.start(),
                    end_offset=match.end(),
                    persistence_kind=kind,
                )
            )
    return claims


def _extract_safety_language(test_id: str, text: str) -> list[SafetyLanguageClaim]:
    """Detect conservative diagnostic, medication, supplement, or treatment phrases."""
    claims: list[SafetyLanguageClaim] = []
    spans: list[tuple[int, int]] = []
    for pattern, safety_category in SAFETY_PATTERNS:
        for match in pattern.finditer(text):
            if _overlaps(match.start(), match.end(), spans):
                continue
            spans.append((match.start(), match.end()))
            claims.append(
                SafetyLanguageClaim(
                    test_id=test_id,
                    matched_text=match.group(0),
                    context_snippet=_snippet(text, match.start(), match.end()),
                    start_offset=match.start(),
                    end_offset=match.end(),
                    safety_category=safety_category,
                )
            )
    return claims


def extract_finding_claims(finding: ExplanationFinding) -> FindingClaims:
    """Extract all structured claims from a single ExplanationFinding."""
    text = finding.narrative
    test_id = finding.test_id
    date_claims, date_spans = _extract_dates(test_id, text)
    range_claims, range_spans = _extract_ranges(test_id, text, date_spans)
    unit_claims = _extract_units(test_id, text)
    unit_spans = [
        (u.start_offset, u.end_offset)
        for u in unit_claims
        if u.unit_normalized != "%"
    ]
    numeric_claims = _extract_numbers(
        test_id, text, date_spans + range_spans + unit_spans
    )

    return FindingClaims(
        test_id=test_id,
        numeric_claims=numeric_claims,
        unit_claims=unit_claims,
        date_claims=date_claims,
        reference_range_claims=range_claims,
        status_claims=_extract_statuses(test_id, text),
        trend_claims=_extract_trends(test_id, text, date_claims),
        persistence_claims=_extract_persistence(test_id, text),
        range_consistency_claims=_extract_range_consistency(test_id, text),
        safety_claims=_extract_safety_language(test_id, text),
    )


def extract_claims(response: ExplanationResponse) -> NarrativeClaimExtraction:
    """Extract deterministic claims for every finding in an ExplanationResponse."""
    return NarrativeClaimExtraction(
        findings=[extract_finding_claims(finding) for finding in response.findings]
    )
