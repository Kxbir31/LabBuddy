"""Pydantic schemas for report upload, management, and laboratory result viewing."""

import datetime

from pydantic import BaseModel, ConfigDict, Field

from api.schemas.common import PaginationMeta
from database.models import DateSource
from services.result_schemas import ParseStatus, RangeType, ResultStatus


class ReportSummaryItem(BaseModel):
    """Summary metadata for one stored laboratory report."""

    model_config = ConfigDict(extra="forbid")

    id: int
    file_name: str
    report_date: datetime.date
    date_source: DateSource
    date_label: str | None = None
    lab_name: str | None = None
    page_count: int
    uploaded_at: datetime.datetime
    is_excluded: bool
    processing_status: str = "processed"
    result_count: int = 0
    verified_count: int = 0
    needs_review_count: int = 0
    unparsed_row_count: int = 0
    abnormal_count: int = 0
    unknown_count: int = 0


class ReportUploadData(BaseModel):
    """Response payload after uploading and processing a laboratory PDF."""

    model_config = ConfigDict(extra="forbid")

    report: ReportSummaryItem
    processing_status: str
    extracted_count: int
    unparsed_row_count: int
    possibly_missed_tests: list[str] = Field(default_factory=list)


class ReportListData(BaseModel):
    """Paginated list of reports owned by the authenticated user."""

    model_config = ConfigDict(extra="forbid")

    items: list[ReportSummaryItem]
    pagination: PaginationMeta


class LabResultViewerItem(BaseModel):
    """Structured laboratory result item separating extracted facts from derived context."""

    model_config = ConfigDict(extra="forbid")

    id: int
    report_id: int
    report_date: datetime.date
    original_name: str
    test_id: str | None = None
    display_name: str
    value: float | None = None
    value_text: str
    unit: str
    unit_normalized: str | None = None
    value_canonical: float | None = None
    ref_original_text: str
    ref_type: RangeType
    ref_low: float | None = None
    ref_high: float | None = None
    status: ResultStatus
    lab_flag: str
    is_lab_critical: bool
    parse_status: ParseStatus
    review_reasons: list[str] = Field(default_factory=list)
    has_history: bool = False
    history_count: int = 0
    derived_watch_state: str | None = None
    derived_streak_length: int | None = None


class ReportExplanationSummary(BaseModel):
    """Lightweight explanation reference attached to a report detail view."""

    model_config = ConfigDict(extra="forbid")

    id: int
    test_id: str
    narrative: str
    source: str
    validation_status: str
    is_stale: bool
    created_at: datetime.datetime


class ReportDetailData(BaseModel):
    """Detailed report view with extracted results and linked AI explanations."""

    model_config = ConfigDict(extra="forbid")

    report: ReportSummaryItem
    extracted_results: list[LabResultViewerItem]
    explanations: list[ReportExplanationSummary] = Field(default_factory=list)


class ReportExcludeRequest(BaseModel):
    """Request body for toggling report exclusion from longitudinal memory."""

    model_config = ConfigDict(extra="forbid")

    excluded: bool


class RegistryParameterOption(BaseModel):
    """Selectable canonical parameter option from SQLite parameter_registry."""

    model_config = ConfigDict(extra="forbid")

    parameter_id: str
    canonical_name: str
    category: str
    canonical_unit: str
    aliases: list[str] = Field(default_factory=list)
    supported_units: list[str] = Field(default_factory=list)


class ReviewQueueItemView(BaseModel):
    """Unresolved result item presented in the human-review queue."""

    model_config = ConfigDict(extra="forbid")

    report_id: int
    report_date: datetime.date
    file_name: str
    lab_name: str | None = None
    processing_status: str
    result_id: int
    original_name: str
    parameter_id: str | None = None
    canonical_name: str | None = None
    value: float | None = None
    value_text: str
    unit: str
    ref_original_text: str
    status: ResultStatus
    lab_flag: str
    parse_status: ParseStatus
    review_reasons: list[str] = Field(default_factory=list)
    source_page: int
    source_position: int
    source_method: str
    source_raw_text: str
    can_confirm_parameter: bool
    suggested_parameters: list[RegistryParameterOption] = Field(default_factory=list)


class ReviewQueueData(BaseModel):
    """Paginated review queue with report and mappable counts."""

    model_config = ConfigDict(extra="forbid")

    items: list[ReviewQueueItemView]
    pagination: PaginationMeta
    reports_needing_review: int
    mappable_count: int


class ResultReviewEventView(BaseModel):
    """Audit event view for a completed parameter confirmation."""

    model_config = ConfigDict(extra="forbid")

    id: int
    result_id: int
    report_id: int
    previous_parameter_id: str | None = None
    new_parameter_id: str
    previous_parse_status: ParseStatus
    new_parse_status: ParseStatus
    previous_review_reasons: list[str] = Field(default_factory=list)
    new_review_reasons: list[str] = Field(default_factory=list)
    reviewer_note: str = ""
    reviewed_at: datetime.datetime


class UnparsedRowItem(BaseModel):
    """Unparsed PDF row preserved in report extraction metadata."""

    model_config = ConfigDict(extra="forbid")

    page_number: int
    position: int
    method: str
    raw_text: str


class ReportReviewDetailData(BaseModel):
    """Report-scoped review view including items, unparsed rows, and audit history."""

    model_config = ConfigDict(extra="forbid")

    report: ReportSummaryItem
    processing_status: str
    items: list[ReviewQueueItemView]
    unparsed_rows: list[UnparsedRowItem] = Field(default_factory=list)
    review_events: list[ResultReviewEventView] = Field(default_factory=list)


class ConfirmParameterRequest(BaseModel):
    """Request body for confirming a canonical parameter_id for a result."""

    model_config = ConfigDict(extra="forbid")

    parameter_id: str = Field(min_length=1, max_length=128)
    reviewer_note: str = Field(default="", max_length=500)


class ConfirmParameterResponseData(BaseModel):
    """Response payload after confirming a parameter mapping."""

    model_config = ConfigDict(extra="forbid")

    result: LabResultViewerItem
    review_event: ResultReviewEventView
    processing_status: str
