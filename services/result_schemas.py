"""Pydantic schemas and reason-code constants for parsed lab results."""

from enum import StrEnum

from pydantic import BaseModel, Field

REASON_UNMAPPED_TEST_NAME = "unmapped_test_name"
REASON_AMBIGUOUS_TEST_NAME = "ambiguous_test_name"
REASON_VALUE_NOT_NUMERIC = "value_not_numeric"
REASON_QUALIFIED_VALUE = "qualified_value_not_supported"
REASON_MISSING_UNIT = "missing_unit"
REASON_UNIT_NOT_RECOGNIZED = "unit_not_recognized_for_test"
REASON_MISSING_RANGE = "missing_range"
REASON_UNPARSEABLE_RANGE = "unparseable_range"
REASON_IMPLAUSIBLE_VALUE = "implausible_value"
REASON_LAB_FLAG_DISAGREES = "lab_flag_disagrees"
REASON_CONFLICTING_DUPLICATE = "conflicting_duplicate"


class RangeType(StrEnum):
    """Classification of a parsed reference range shape."""

    TWO_SIDED = "TWO_SIDED"
    UPPER_ONLY = "UPPER_ONLY"
    LOWER_ONLY = "LOWER_ONLY"
    MISSING = "MISSING"
    UNPARSEABLE = "UNPARSEABLE"


class ResultStatus(StrEnum):
    """Clinical status of a numeric value against its own reference range."""

    LOW = "LOW"
    HIGH = "HIGH"
    NORMAL = "NORMAL"
    UNKNOWN = "UNKNOWN"


class ParseStatus(StrEnum):
    """Whether a parsed result is clean or requires human review."""

    VERIFIED = "VERIFIED"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class ExtractionMethod(StrEnum):
    """How a raw candidate was extracted from the PDF page."""

    TABLE = "TABLE"
    TEXT_LINE = "TEXT_LINE"


class SourceInfo(BaseModel):
    """Exact provenance of a row or line in the source PDF."""

    page_number: int = Field(ge=1)
    position: int = Field(ge=1)
    method: ExtractionMethod
    raw_text: str


class RawResultCandidate(BaseModel):
    """Stage 1 extracted strings before any parsing or interpretation."""

    name_text: str
    value_text: str
    unit_text: str = ""
    range_text: str = ""
    flag_text: str = ""
    source: SourceInfo


class ParsedRange(BaseModel):
    """Parsed reference bounds together with the original printed text."""

    low: float | None = None
    high: float | None = None
    low_inclusive: bool = True
    high_inclusive: bool = True
    range_type: RangeType
    original_text: str


class ParsedResult(BaseModel):
    """Stage 2 interpreted lab result with preserved source provenance."""

    original_name: str
    test_id: str | None = None
    canonical_name: str | None = None
    value: float | None = None
    value_text: str
    unit: str
    unit_normalized: str | None = None
    value_canonical: float | None = None
    reference: ParsedRange
    ref_low_canonical: float | None = None
    ref_high_canonical: float | None = None
    status: ResultStatus
    lab_flag: str = ""
    is_lab_critical: bool = False
    parse_status: ParseStatus
    review_reasons: list[str] = Field(default_factory=list)
    source: SourceInfo


class MissedTestHint(BaseModel):
    """Hint for a catalog alias seen in page text with no extracted result."""

    page_number: int = Field(ge=1)
    matched_alias: str
    candidate_test_ids: list[str]


class ParseOutcome(BaseModel):
    """Full output of parsing an ingested PDF report."""

    results: list[ParsedResult]
    unparsed_rows: list[SourceInfo]
    possibly_missed_tests: list[MissedTestHint] = Field(default_factory=list)
