"""Pydantic models representing rows stored in SQLite."""

import datetime
from enum import StrEnum

from typing import Any

from pydantic import AliasChoices, BaseModel, Field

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
    processing_status: str = "processed"
    extraction_metadata: dict[str, Any] = Field(default_factory=dict)
    is_excluded: bool


class StoredResult(BaseModel):
    """Database record for one parsed lab result row."""

    id: int
    report_id: int
    original_name: str
    parameter_id: str | None = Field(
        default=None, validation_alias=AliasChoices("parameter_id", "test_id")
    )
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
    extraction_confidence: float | None = None
    source_page: int
    source_position: int
    source_method: ExtractionMethod
    source_raw_text: str

    @property
    def test_id(self) -> str | None:
        return self.parameter_id


class HistoryPoint(BaseModel):
    """Single chronological observation of a parameter across reports."""

    report_id: int
    report_date: datetime.date
    lab_name: str | None
    result_id: int
    parameter_id: str | None = Field(
        default=None, validation_alias=AliasChoices("parameter_id", "test_id")
    )
    original_name: str
    canonical_name: str | None = None
    value: float | None
    value_text: str = ""
    value_canonical: float | None
    unit: str
    unit_normalized: str | None
    canonical_unit: str | None = None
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
    source_page: int | None = None
    source_position: int | None = None
    source_method: ExtractionMethod | None = None
    source_raw_text: str | None = None

    @property
    def test_id(self) -> str | None:
        return self.parameter_id


class TransitionRecord(BaseModel):
    """Derived transition between two consecutive comparable observations."""

    user_id: str | None = None
    report_id: int
    previous_report_id: int
    parameter_id: str = Field(
        validation_alias=AliasChoices("parameter_id", "test_id")
    )
    label: str
    previous_status: ResultStatus
    current_status: ResultStatus
    previous_value_canonical: float | None
    current_value_canonical: float | None
    absolute_change: float | None
    percent_change: float | None
    range_differs: bool
    created_at: datetime.datetime

    @property
    def test_id(self) -> str:
        return self.parameter_id


class TestProfile(BaseModel):
    """Derived longitudinal summary profile for one (user_id, parameter_id)."""

    user_id: str
    parameter_id: str = Field(
        validation_alias=AliasChoices("parameter_id", "test_id")
    )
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

    @property
    def test_id(self) -> str:
        return self.parameter_id


class ParameterRegistryEntry(BaseModel):
    """Canonical laboratory parameter stored in SQLite parameter_registry."""

    parameter_id: str
    canonical_name: str
    display_name: str
    category: str
    canonical_unit: str
    plausible_min: float | None = None
    plausible_max: float | None = None
    is_active: bool = True
    registry_version: str = "1.0"
    parameter_metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime.datetime | None = None
    updated_at: datetime.datetime | None = None


class ParameterAliasEntry(BaseModel):
    """Normalized alias mapping to a canonical parameter_id."""

    id: int | None = None
    parameter_id: str
    alias_raw: str
    alias_normalized: str


class UnitConversionEntry(BaseModel):
    """Parameter-specific unit conversion toward canonical_unit."""

    id: int | None = None
    parameter_id: str
    unit_raw: str
    unit_normalized_key: str
    scale_factor: float
    offset_value: float = 0.0


class LegacyParameterMappingEntry(BaseModel):
    """Audit record for v1 test_id -> v2 parameter_id migration."""

    legacy_test_id: str
    canonical_parameter_id: str | None = None
    mapping_status: str
    mapping_source: str
    review_metadata: dict[str, Any] = Field(default_factory=dict)
    migrated_at: datetime.datetime


class ResultReviewEvent(BaseModel):
    """Immutable audit record for a human-confirmed parameter mapping."""

    id: int
    result_id: int
    report_id: int
    user_id: str
    previous_parameter_id: str | None = None
    new_parameter_id: str
    previous_parse_status: ParseStatus
    new_parse_status: ParseStatus
    previous_review_reasons: list[str]
    new_review_reasons: list[str]
    reviewer_note: str = ""
    reviewed_at: datetime.datetime


class ReviewQueueItem(BaseModel):
    """Joined report + result row requiring human review."""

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
    review_reasons: list[str]
    source_page: int
    source_position: int
    source_method: ExtractionMethod
    source_raw_text: str
    can_confirm_parameter: bool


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


class ResetOperationStatus(StrEnum):
    """Durable state machine statuses for user-data reset operations."""

    REQUESTED = "REQUESTED"
    CHAT_DELETE_PENDING = "CHAT_DELETE_PENDING"
    CLINICAL_DELETE_PENDING = "CLINICAL_DELETE_PENDING"
    FINALIZATION_PENDING = "FINALIZATION_PENDING"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    COMPLETED = "COMPLETED"


class ResetOperationPhase(StrEnum):
    """Last entered reset phase retained across RECOVERY_REQUIRED transitions."""

    REQUESTED = "REQUESTED"
    CHAT_DELETE = "CHAT_DELETE"
    CLINICAL_DELETE = "CLINICAL_DELETE"
    FINALIZATION = "FINALIZATION"
    COMPLETED = "COMPLETED"


class ResetOwnershipState(StrEnum):
    """Durable clinical ownership handoff states for two-phase reset worker takeover."""

    UNCLAIMED = "UNCLAIMED"
    TAKEOVER_PENDING = "TAKEOVER_PENDING"
    ACTIVE = "ACTIVE"
    COMPLETED = "COMPLETED"


class ResetOperationRecord(BaseModel):
    """Durable journal record tracking a single user-data reset operation."""

    operation_id: str
    user_id: str
    idempotency_key: str
    status: ResetOperationStatus
    phase: ResetOperationPhase
    attempt_count: int = 0
    last_failure_code: str | None = None
    worker_id: str | None = None
    lease_expires_at: datetime.datetime | None = None
    claim_generation: int = 0
    ownership_state: ResetOwnershipState = ResetOwnershipState.UNCLAIMED
    pending_worker_id: str | None = None
    pending_claim_generation: int | None = None
    activation_token: str | None = None
    completion_token: str | None = None
    created_at: datetime.datetime
    updated_at: datetime.datetime
    completed_at: datetime.datetime | None = None


class ResetWorkerClaim(BaseModel):
    """Fenced execution claim token held by the currently active reset worker."""

    operation_id: str
    user_id: str
    worker_id: str
    claim_generation: int
    lease_expires_at: str = ""


class MutationPermit(BaseModel):
    """Active SQLite-backed admission permit bound to a mutation gate epoch."""

    permit_id: str
    user_id: str
    operation_name: str
    worker_id: str
    gate_epoch: int


class ChatWritePermit(BaseModel):
    """Active ADK-chat-database-native writer permit bound to a chat gate generation."""

    permit_id: str
    user_id: str
    operation_name: str
    worker_id: str
    generation: int


class ResetChatFenceClaim(BaseModel):
    """Reset worker authorization propagated into the ADK chat database gate."""

    operation_id: str
    user_id: str
    worker_id: str
    claim_generation: int
    chat_generation: int
    reset_fence_generation: int = 0
    lease_expires_at: str = ""


class ResetActivationAuthorization(BaseModel):
    """Durable clinical activation token authorizing Stage D chat-gate activation."""

    operation_id: str
    user_id: str
    worker_id: str
    claim_generation: int
    activation_token: str


class ResetCompletionAuthorization(BaseModel):
    """Single-use completion authorization issued after clinical deletion for chat-gate reopening."""

    operation_id: str
    user_id: str
    worker_id: str
    claim_generation: int
    completion_token: str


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
