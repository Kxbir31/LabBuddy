"""Pydantic schemas for AI explanation generation and explanation history."""

import datetime

from pydantic import BaseModel, ConfigDict, Field

from api.schemas.common import PaginationMeta
from services.result_schemas import ResultStatus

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


class ReportExplanationListItem(BaseModel):
    """Report selector row for the report-centric AI Explanations UI."""

    model_config = ConfigDict(extra="forbid")

    report_id: int
    report_label: str
    file_name: str
    report_date: datetime.date
    lab_name: str | None = None
    is_excluded: bool
    verified_test_count: int
    abnormal_count: int
    high_count: int
    low_count: int
    has_explanation: bool
    latest_source: str | None = None
    latest_is_stale: bool = False


class ReportFindingItem(BaseModel):
    """Single verified laboratory result inside a report analysis view."""

    model_config = ConfigDict(extra="forbid")

    test_id: str | None = None
    test_name: str
    value: float | None = None
    value_text: str
    unit: str
    ref_original_text: str
    status: ResultStatus
    is_lab_critical: bool
    narrative: str | None = None
    previous_value: float | None = None
    previous_date: datetime.date | None = None
    trend_label: str | None = None


class ReportExplanationView(BaseModel):
    """Persisted comprehensive report-level explanation."""

    model_config = ConfigDict(extra="forbid")

    id: int
    report_id: int
    report_label: str
    summary_text: str
    source: str
    retried: bool
    validation_status: str
    warnings: list[dict[str, object]] = Field(default_factory=list)
    patient_limitations: list[str] = Field(default_factory=list)
    findings: list[dict[str, object]] = Field(default_factory=list)
    report_ids: list[int] = Field(default_factory=list)
    is_stale: bool
    created_at: datetime.datetime
    disclaimer: str = MEDICAL_DISCLAIMER


class ReportAnalysisDetailData(BaseModel):
    """Complete report-level analysis response combining verified results and explanations."""

    model_config = ConfigDict(extra="forbid")

    report_id: int
    report_label: str
    file_name: str
    report_date: datetime.date
    lab_name: str | None = None
    is_excluded: bool
    high_findings: list[ReportFindingItem] = Field(default_factory=list)
    low_findings: list[ReportFindingItem] = Field(default_factory=list)
    other_findings: list[ReportFindingItem] = Field(default_factory=list)
    normal_findings: list[ReportFindingItem] = Field(default_factory=list)
    latest_explanation: ReportExplanationView | None = None
    explanation_history: list[ReportExplanationView] = Field(default_factory=list)
    disclaimer: str = MEDICAL_DISCLAIMER
