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
    result_count: int = 0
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
