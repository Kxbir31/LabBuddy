"""Pydantic schemas for Phase 5C.2 deterministic narrative validation."""

from enum import StrEnum

from pydantic import BaseModel, Field


class IssueSeverity(StrEnum):
    """Severity level for a detected narrative validation issue."""

    BLOCK = "BLOCK"
    WARN = "WARN"
    INFO = "INFO"


class ValidationStatus(StrEnum):
    """Overall or per-finding validation status."""

    VALID = "VALID"
    VALID_WITH_WARNINGS = "VALID_WITH_WARNINGS"
    INVALID = "INVALID"


class WarningCategory(StrEnum):
    """Structured diagnostic category for validation warnings and blocks."""

    FACT_MISMATCH = "FACT_MISMATCH"
    TEST_IDENTITY_MISMATCH = "TEST_IDENTITY_MISMATCH"
    UNIT_MISMATCH = "UNIT_MISMATCH"
    REFERENCE_RANGE_MISMATCH = "REFERENCE_RANGE_MISMATCH"
    HISTORICAL_COMPARISON_MISMATCH = "HISTORICAL_COMPARISON_MISMATCH"
    AMBIGUOUS_VALUE = "AMBIGUOUS_VALUE"
    MISSING_CONTEXT = "MISSING_CONTEXT"
    UNSUPPORTED_MEDICAL_CLAIM = "UNSUPPORTED_MEDICAL_CLAIM"


class ValidationIssue(BaseModel):
    """Single deterministic validation finding for a narrative claim."""

    test_id: str
    severity: IssueSeverity
    category: str
    warning_category: WarningCategory | None = None
    matched_text: str
    message: str
    requires_retry: bool


class FindingValidationResult(BaseModel):
    """Validation result for a single test finding."""

    test_id: str
    status: ValidationStatus
    issues: list[ValidationIssue] = Field(default_factory=list)
    retry_feedback: list[str] = Field(default_factory=list)


class NarrativeValidationResult(BaseModel):
    """Complete validation outcome for an ExplanationResponse."""

    status: ValidationStatus
    is_valid: bool
    requires_retry: bool
    finding_results: list[FindingValidationResult] = Field(default_factory=list)
    issues: list[ValidationIssue] = Field(default_factory=list)
    retry_feedback: list[str] = Field(default_factory=list)
