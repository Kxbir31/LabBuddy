"""Pydantic models representing rows stored in SQLite."""

import datetime
from enum import StrEnum

from pydantic import BaseModel

from services.result_schemas import (
    ExtractionMethod,
    ParseStatus,
    RangeType,
    ResultStatus,
)


class DateSource(StrEnum):
    """How a report's filing date was established."""

    PARSED = "parsed"
    USER_CONFIRMED = "user_confirmed"


class StoredReport(BaseModel):
    """Database record for an ingested PDF report."""

    id: int
    user_id: str
    file_hash: str
    file_name: str
    report_date: datetime.date
    date_source: DateSource
    date_label: str | None
    lab_name: str | None
    page_count: int
    uploaded_at: datetime.datetime
    is_excluded: bool


class StoredResult(BaseModel):
    """Database record for one parsed lab result row."""

    id: int
    report_id: int
    original_name: str
    test_id: str | None
    canonical_name: str | None
    value: float | None
    value_text: str
    unit: str
    unit_normalized: str | None
    value_canonical: float | None
    ref_original_text: str
    ref_type: RangeType
    ref_low: float | None
    ref_high: float | None
    ref_low_inclusive: bool
    ref_high_inclusive: bool
    ref_low_canonical: float | None
    ref_high_canonical: float | None
    status: ResultStatus
    lab_flag: str
    is_lab_critical: bool
    parse_status: ParseStatus
    review_reasons: list[str]
    source_page: int
    source_position: int
    source_method: ExtractionMethod
    source_raw_text: str


class HistoryPoint(BaseModel):
    """Single chronological observation of a test across reports."""

    report_id: int
    report_date: datetime.date
    lab_name: str | None
    result_id: int
    test_id: str | None = None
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
    parse_status: ParseStatus
    lab_flag: str
    is_lab_critical: bool
    is_excluded: bool = False
    file_name: str | None = None
    date_source: DateSource | None = None


class TransitionRecord(BaseModel):
    """Derived transition between two consecutive comparable observations."""

    report_id: int
    previous_report_id: int
    test_id: str
    label: str
    previous_status: ResultStatus
    current_status: ResultStatus
    previous_value_canonical: float | None
    current_value_canonical: float | None
    absolute_change: float | None
    percent_change: float | None
    range_differs: bool
    created_at: datetime.datetime


class TestProfile(BaseModel):
    """Derived longitudinal summary profile for one (user_id, test_id)."""

    user_id: str
    test_id: str
    times_seen: int
    times_abnormal: int
    baseline_value_canonical: float | None
    current_status: ResultStatus
    streak_length: int
    first_abnormal_date: datetime.date | None
    last_abnormal_date: datetime.date | None
    last_report_id: int | None
    watch_state: str
    updated_at: datetime.datetime


class StoredExplanationNote(BaseModel):
    """Persisted interpretive explanation note stored in analysis_notes."""

    id: int
    report_id: int
    user_id: str
    test_id: str
    narrative: str
    source: str
    retried: bool
    validation_status: str
    warnings: list[dict[str, object]]
    report_ids: list[int]
    context_fingerprint: str
    error_category: str | None = None
    model_name: str | None = None
    schema_version: str = "1.0"
    created_at: datetime.datetime


class ExplanationNoteCreate(BaseModel):
    """Input payload for persisting an accepted explanation note."""

    report_id: int
    user_id: str
    test_id: str
    narrative: str
    source: str
    retried: bool
    validation_status: str
    warnings: list[dict[str, object]]
    report_ids: list[int]
    context_fingerprint: str
    error_category: str | None = None
    model_name: str | None = None
    schema_version: str = "1.0"


class StoredUser(BaseModel):
    """Database record for a registered application user."""

    id: str
    email: str
    full_name: str
    password_hash: str
    is_active: bool
    created_at: datetime.datetime


class StoredSession(BaseModel):
    """Database record for an authenticated user session."""

    token_hash: str
    user_id: str
    expires_at: datetime.datetime
    created_at: datetime.datetime
    revoked_at: datetime.datetime | None = None


class ReportExplanationCreate(BaseModel):
    """Input payload for persisting a report-level explanation."""

    report_id: int
    user_id: str
    report_label: str
    summary_text: str
    source: str
    retried: bool
    validation_status: str
    warnings: list[dict[str, object]]
    findings: list[dict[str, object]]
    report_ids: list[int]
    context_fingerprint: str
    model_name: str | None = None
    schema_version: str = "1.0"


class StoredReportExplanation(BaseModel):
    """Persisted report-level explanation stored in report_explanations."""

    id: int
    report_id: int
    user_id: str
    report_label: str
    summary_text: str
    source: str
    retried: bool
    validation_status: str
    warnings: list[dict[str, object]]
    findings: list[dict[str, object]]
    report_ids: list[int]
    context_fingerprint: str
    model_name: str | None = None
    schema_version: str = "1.0"
    created_at: datetime.datetime
