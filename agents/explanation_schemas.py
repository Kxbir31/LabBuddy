"""Pydantic schemas for the Phase 5A explanation contract and context."""

import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator

from services.result_schemas import RangeType, ResultStatus


class ExplanationFinding(BaseModel):
    """Single narrative finding returned by the future explanation agent."""

    model_config = ConfigDict(extra="forbid")

    test_id: str
    narrative: str

    @field_validator("test_id", "narrative")
    @classmethod
    def _must_not_be_blank(cls, value: str) -> str:
        """Reject empty or whitespace-only identifiers and narratives."""
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be empty or whitespace-only.")
        return cleaned


class ExplanationResponse(BaseModel):
    """Schema-bound LLM response containing only test IDs and narratives."""

    model_config = ConfigDict(extra="forbid")

    findings: list[ExplanationFinding] = Field(default_factory=list)


class ObservationContext(BaseModel):
    """One verified historical observation with its own preserved range."""

    report_id: int
    report_date: datetime.date
    lab_name: str | None
    original_name: str
    value: float | None
    value_canonical: float | None
    unit: str
    unit_normalized: str | None
    ref_original_text: str
    ref_type: RangeType
    ref_low_canonical: float | None
    ref_high_canonical: float | None
    ref_low_inclusive: bool
    ref_high_inclusive: bool
    status: ResultStatus
    lab_flag: str
    is_lab_critical: bool


class TransitionContext(BaseModel):
    """Precomputed transition between two consecutive historical observations."""

    previous_report_id: int
    report_id: int
    previous_date: datetime.date
    current_date: datetime.date
    label: str
    previous_status: ResultStatus
    current_status: ResultStatus
    previous_value_canonical: float | None
    current_value_canonical: float | None
    absolute_change: float | None
    percent_change: float | None
    range_differs: bool
    previous_ref_original_text: str
    current_ref_original_text: str


class ProfileSummaryContext(BaseModel):
    """Precomputed longitudinal profile statistics for one test."""

    times_seen: int
    times_abnormal: int
    baseline_value_canonical: float | None
    current_status: ResultStatus
    streak_length: int
    first_abnormal_date: datetime.date | None
    last_abnormal_date: datetime.date | None
    last_report_id: int | None
    watch_state: str


class TestExplanationContext(BaseModel):
    """Complete deterministic fact bundle for explaining one test's history."""

    test_id: str
    display_name: str
    observations: list[ObservationContext]
    transitions: list[TransitionContext] = Field(default_factory=list)
    profile: ProfileSummaryContext | None = None


class ReportExplanationContext(BaseModel):
    """Top-level explanation context bundle for a user's verified tests."""

    user_id: str
    tests: list[TestExplanationContext] = Field(default_factory=list)
