"""Structured, ADK-ready Pydantic output models for deterministic longitudinal queries."""

import datetime

from pydantic import BaseModel, Field

from database.models import DateSource
from services.result_schemas import ExtractionMethod, ParseStatus, ResultStatus


class ObservationProvenance(BaseModel):
    """Source report and PDF extraction provenance for one observation."""

    report_id: int
    report_date: datetime.date
    lab_name: str | None = None
    file_name: str | None = None
    date_source: DateSource | None = None
    source_page: int | None = None
    source_position: int | None = None
    source_method: ExtractionMethod | None = None
    source_raw_text: str | None = None


class LongitudinalObservation(BaseModel):
    """Single structured laboratory observation returned by deterministic queries."""

    result_id: int
    report_id: int
    report_date: datetime.date
    lab_name: str | None = None
    original_name: str
    parameter_id: str | None = None
    canonical_name: str | None = None
    value: float | None = None
    value_text: str = ""
    unit: str
    unit_normalized: str | None = None
    value_canonical: float | None = None
    canonical_unit: str | None = None
    ref_original_text: str
    ref_low_canonical: float | None = None
    ref_high_canonical: float | None = None
    status: ResultStatus
    parse_status: ParseStatus
    lab_flag: str
    is_lab_critical: bool
    is_excluded: bool
    date_source: DateSource | None = None
    provenance: ObservationProvenance


class ParameterHistoryQueryResult(BaseModel):
    """Chronological observations for a single canonical parameter."""

    query_type: str = "parameter_history"
    parameter_id: str
    parameter_name: str | None = None
    category: str | None = None
    canonical_unit: str | None = None
    is_active: bool | None = None
    history_available: bool
    observations: list[LongitudinalObservation] = Field(default_factory=list)
    unverified_observations: list[LongitudinalObservation] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class LatestObservationItem(BaseModel):
    """Latest eligible observation for one requested parameter."""

    parameter_id: str
    parameter_name: str | None = None
    category: str | None = None
    canonical_unit: str | None = None
    is_active: bool | None = None
    history_available: bool
    observation: LongitudinalObservation | None = None
    limitations: list[str] = Field(default_factory=list)


class LatestObservationsQueryResult(BaseModel):
    """Batch latest-observation lookup across one or more parameters."""

    query_type: str = "latest_observations"
    as_of_date: datetime.date | None = None
    items: list[LatestObservationItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class ObservationComparisonDetail(BaseModel):
    """Deterministic numerical and status comparison between two observations."""

    comparable: bool
    incomparable_reason: str | None = None
    previous_value_canonical: float | None = None
    current_value_canonical: float | None = None
    unit: str | None = None
    absolute_change: float | None = None
    percent_change: float | None = None
    direction: str | None = None
    previous_status: ResultStatus | None = None
    current_status: ResultStatus | None = None
    status_transition: str | None = None
    previous_ref_original_text: str | None = None
    current_ref_original_text: str | None = None
    range_differs: bool | None = None


class ParameterComparisonQueryResult(BaseModel):
    """Comparison between a current and previous observation of one parameter."""

    query_type: str = "compare_parameter_observations"
    parameter_id: str
    parameter_name: str | None = None
    comparison_available: bool
    current_observation: LongitudinalObservation | None = None
    previous_observation: LongitudinalObservation | None = None
    comparison: ObservationComparisonDetail | None = None
    limitations: list[str] = Field(default_factory=list)


class SnapshotItem(BaseModel):
    """Latest observation plus optional prior comparison for one parameter."""

    parameter_id: str
    canonical_name: str | None = None
    category: str | None = None
    canonical_unit: str | None = None
    is_active: bool | None = None
    history_available: bool
    latest_value: float | None = None
    latest_value_canonical: float | None = None
    latest_unit: str | None = None
    latest_report_date: datetime.date | None = None
    lab_name: str | None = None
    status: ResultStatus | None = None
    previous_value: float | None = None
    previous_value_canonical: float | None = None
    previous_exists: bool = False
    absolute_difference: float | None = None
    comparable: bool = False
    incomparable_reason: str | None = None
    provenance: ObservationProvenance | None = None
    limitations: list[str] = Field(default_factory=list)


class UserSnapshotQueryResult(BaseModel):
    """Multi-parameter snapshot for an authenticated user."""

    query_type: str = "user_snapshot"
    as_of_date: datetime.date | None = None
    items: list[SnapshotItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class ParameterProfileQueryResult(BaseModel):
    """Stored longitudinal summary profile from test_profiles."""

    query_type: str = "parameter_profile"
    parameter_id: str
    parameter_name: str | None = None
    profile_available: bool
    times_seen: int | None = None
    times_abnormal: int | None = None
    baseline_value_canonical: float | None = None
    current_status: ResultStatus | None = None
    streak_length: int | None = None
    first_abnormal_date: datetime.date | None = None
    last_abnormal_date: datetime.date | None = None
    last_report_id: int | None = None
    watch_state: str | None = None
    updated_at: datetime.datetime | None = None
    limitations: list[str] = Field(default_factory=list)


class TransitionItem(BaseModel):
    """One chronological transition from change_log."""

    report_id: int
    previous_report_id: int
    parameter_id: str
    label: str
    previous_status: ResultStatus
    current_status: ResultStatus
    previous_value_canonical: float | None = None
    current_value_canonical: float | None = None
    absolute_change: float | None = None
    percent_change: float | None = None
    range_differs: bool
    created_at: datetime.datetime


class ParameterTransitionsQueryResult(BaseModel):
    """Chronological transition history for one parameter."""

    query_type: str = "parameter_transitions"
    parameter_id: str
    parameter_name: str | None = None
    transitions_available: bool
    transitions: list[TransitionItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)


class AbnormalParameterItem(BaseModel):
    """Parameter whose latest eligible verified observation is HIGH or LOW."""

    parameter_id: str
    canonical_name: str | None = None
    category: str | None = None
    canonical_unit: str | None = None
    latest_value: float | None = None
    latest_value_canonical: float | None = None
    latest_unit: str | None = None
    status: ResultStatus
    ref_original_text: str
    report_id: int
    report_date: datetime.date
    lab_name: str | None = None
    previous_observation: LongitudinalObservation | None = None
    status_changed_from_previous: bool | None = None
    previous_status: ResultStatus | None = None
    provenance: ObservationProvenance


class LatestAbnormalQueryResult(BaseModel):
    """Summary of all parameters whose latest eligible observation is HIGH or LOW."""

    query_type: str = "latest_abnormal_parameters"
    as_of_date: datetime.date | None = None
    abnormal_count: int = 0
    items: list[AbnormalParameterItem] = Field(default_factory=list)
    limitations: list[str] = Field(default_factory=list)
