"""Pydantic schemas for AI explanation generation and explanation history."""

import datetime

from pydantic import BaseModel, ConfigDict, Field

from api.schemas.common import PaginationMeta

MEDICAL_DISCLAIMER = (
    "This explanation is for informational purposes only and is not a medical "
    "diagnosis, treatment recommendation, or substitute for professional medical advice."
)


class GenerateExplanationsRequest(BaseModel):
    """Request payload for generating grounded explanations for selected tests."""

    model_config = ConfigDict(extra="forbid")

    test_ids: list[str] | None = Field(default=None, min_length=1)


class ExplanationNoteView(BaseModel):
    """User-facing explanation record with staleness and report date context."""

    model_config = ConfigDict(extra="forbid")

    id: int
    report_id: int
    test_id: str
    test_name: str
    narrative: str
    source: str
    retried: bool
    validation_status: str
    warnings: list[dict[str, object]] = Field(default_factory=list)
    report_ids: list[int] = Field(default_factory=list)
    report_dates: list[datetime.date] = Field(default_factory=list)
    is_stale: bool
    created_at: datetime.datetime
    disclaimer: str = MEDICAL_DISCLAIMER


class GenerateExplanationsData(BaseModel):
    """Response payload after generating and persisting explanations."""

    model_config = ConfigDict(extra="forbid")

    generated: list[ExplanationNoteView]
    pipeline_status: str
    disclaimer: str = MEDICAL_DISCLAIMER


class ExplanationListData(BaseModel):
    """Paginated list of stored explanations owned by the authenticated user."""

    model_config = ConfigDict(extra="forbid")

    items: list[ExplanationNoteView]
    pagination: PaginationMeta


class ExplanationHistoryData(BaseModel):
    """Historical explanation records for a single laboratory test."""

    model_config = ConfigDict(extra="forbid")

    test_id: str
    test_name: str
    latest_is_stale: bool
    items: list[ExplanationNoteView]
    pagination: PaginationMeta
