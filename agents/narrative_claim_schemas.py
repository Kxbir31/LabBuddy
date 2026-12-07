"""Pydantic schemas for deterministic claims extracted from LLM narratives."""

import datetime
from enum import StrEnum

from pydantic import BaseModel, Field

from services.result_schemas import RangeType, ResultStatus


class ClaimCategory(StrEnum):
    """Category of factual or safety claim extracted from a narrative."""

    NUMERIC = "NUMERIC"
    UNIT = "UNIT"
    DATE = "DATE"
    REFERENCE_RANGE = "REFERENCE_RANGE"
    STATUS = "STATUS"
    TREND = "TREND"
    PERSISTENCE = "PERSISTENCE"
    RANGE_CONSISTENCY = "RANGE_CONSISTENCY"
    SAFETY_LANGUAGE = "SAFETY_LANGUAGE"


class NumericKind(StrEnum):
    """Contextual role of a numeric claim in narrative prose."""

    MEASUREMENT = "MEASUREMENT"
    ABSOLUTE_CHANGE = "ABSOLUTE_CHANGE"
    PERCENTAGE = "PERCENTAGE"
    COUNT_OR_OTHER = "COUNT_OR_OTHER"


class BaseClaim(BaseModel):
    """Common provenance fields shared by all extracted claims."""

    test_id: str
    category: ClaimCategory
    matched_text: str
    context_snippet: str
    start_offset: int = Field(ge=0)
    end_offset: int = Field(ge=0)
    is_ambiguous: bool = False


class NumericClaim(BaseClaim):
    """A numeric value or percentage mentioned in the narrative."""

    category: ClaimCategory = ClaimCategory.NUMERIC
    value: float | None = None
    kind: NumericKind = NumericKind.MEASUREMENT
    has_change_cue: bool = False


class UnitClaim(BaseClaim):
    """A laboratory unit token mentioned in the narrative."""

    category: ClaimCategory = ClaimCategory.UNIT
    unit_text: str
    unit_normalized: str | None = None


class DateClaim(BaseClaim):
    """A date mention extracted from the narrative."""

    category: ClaimCategory = ClaimCategory.DATE
    parsed_date: datetime.date | None = None


class ReferenceRangeClaim(BaseClaim):
    """A reference-range or boundary-comparison claim."""

    category: ClaimCategory = ClaimCategory.REFERENCE_RANGE
    low: float | None = None
    high: float | None = None
    range_type: RangeType = RangeType.UNPARSEABLE
    unit_text: str | None = None
    is_boundary_comparison: bool = False


class StatusClaim(BaseClaim):
    """A laboratory status or range-position statement."""

    category: ClaimCategory = ClaimCategory.STATUS
    status_label: str
    normalized_status: ResultStatus | None = None


class TrendClaim(BaseClaim):
    """A directional or longitudinal trend phrase."""

    category: ClaimCategory = ClaimCategory.TREND
    trend_phrase: str
    normalized_trend: str | None = None
    sentence_dates: list[datetime.date] = Field(default_factory=list)
    sentence_months: list[int] = Field(default_factory=list)


class RangeConsistencyClaim(BaseClaim):
    """A claim about whether historical reference ranges remained identical or differed."""

    category: ClaimCategory = ClaimCategory.RANGE_CONSISTENCY
    claims_unchanged: bool


class PersistenceClaim(BaseClaim):
    """A statement about persistence, isolation, recurrence, or resolution."""

    category: ClaimCategory = ClaimCategory.PERSISTENCE
    persistence_kind: str
    mentioned_count: int | None = None


class SafetyLanguageClaim(BaseClaim):
    """Potentially prohibited diagnostic or treatment-advice language."""

    category: ClaimCategory = ClaimCategory.SAFETY_LANGUAGE
    safety_category: str


class FindingClaims(BaseModel):
    """All claims extracted from one ExplanationFinding."""

    test_id: str
    numeric_claims: list[NumericClaim] = Field(default_factory=list)
    unit_claims: list[UnitClaim] = Field(default_factory=list)
    date_claims: list[DateClaim] = Field(default_factory=list)
    reference_range_claims: list[ReferenceRangeClaim] = Field(default_factory=list)
    status_claims: list[StatusClaim] = Field(default_factory=list)
    trend_claims: list[TrendClaim] = Field(default_factory=list)
    persistence_claims: list[PersistenceClaim] = Field(default_factory=list)
    range_consistency_claims: list[RangeConsistencyClaim] = Field(default_factory=list)
    safety_claims: list[SafetyLanguageClaim] = Field(default_factory=list)


class NarrativeClaimExtraction(BaseModel):
    """Complete set of extracted claims for an ExplanationResponse."""

    findings: list[FindingClaims] = Field(default_factory=list)
