"""Pydantic schemas for dashboard summary and longitudinal test analytics."""

import datetime

from pydantic import BaseModel, ConfigDict, Field

from services.result_schemas import RangeType, ResultStatus

ANALYTICS_DISCLAIMER = (
    "Longitudinal analytics summarize verified laboratory measurements over time. "
    "Numeric trends do not indicate diagnosis or disease progression."
)


class DashboardLatestResultItem(BaseModel):
    """Latest verified measurement summary for dashboard display."""

    model_config = ConfigDict(extra="forbid")

    test_id: str
    test_name: str
    report_id: int
    report_date: datetime.date
    value: float | None = None
    value_text: str
    unit: str
    ref_original_text: str
    status: ResultStatus
    is_lab_critical: bool


class DashboardTrendObservation(BaseModel):
    """Single chronological numerical observation for dashboard trend charts."""

    model_config = ConfigDict(extra="forbid")

    report_id: int
    file_name: str | None = None
    report_date: datetime.date
    value: float
    value_canonical: float
    unit: str
    unit_normalized: str | None = None
    ref_original_text: str = ""
    ref_low_canonical: float | None = None
    ref_high_canonical: float | None = None
    status: ResultStatus


class DashboardTrendItem(BaseModel):
    """Summary and complete chronological series for a tracked marker on Dashboard."""

    model_config = ConfigDict(extra="forbid")

    test_id: str
    test_name: str
    times_seen: int
    current_status: ResultStatus
    watch_state: str
    latest_date: datetime.date | None = None
    has_stale_explanation: bool = False
    latest_value: float | None = None
    latest_value_text: str = ""
    previous_value: float | None = None
    previous_date: datetime.date | None = None
    unit: str = ""
    canonical_unit: str | None = None
    ref_original_text: str = ""
    ref_low: float | None = None
    ref_high: float | None = None
    reference_range_consistent: bool = False
    unit_mismatch: bool = False
    comparable_change: bool = False
    absolute_change: float | None = None
    percent_change: float | None = None
    lowest_value: float | None = None
    highest_value: float | None = None
    priority_rank: int = 4
    observations: list[DashboardTrendObservation] = Field(default_factory=list)


class DashboardData(BaseModel):
    """Overview metrics for the user's dashboard without any arbitrary health score."""

    model_config = ConfigDict(extra="forbid")

    total_reports: int
    active_reports: int
    latest_report_date: datetime.date | None = None
    tracked_tests_count: int
    high_results: list[DashboardLatestResultItem] = Field(default_factory=list)
    low_results: list[DashboardLatestResultItem] = Field(default_factory=list)
    other_results: list[DashboardLatestResultItem] = Field(default_factory=list)
    normal_results: list[DashboardLatestResultItem] = Field(default_factory=list)
    latest_abnormal_results: list[DashboardLatestResultItem] = Field(
        default_factory=list
    )
    recently_updated_tests: list[DashboardLatestResultItem] = Field(
        default_factory=list
    )
    available_trends: list[DashboardTrendItem] = Field(default_factory=list)
    explanations_total: int = 0
    explanations_stale: int = 0


class TrackedTestSummary(BaseModel):
    """Selectable test summary for analytics and explanation workflows."""

    model_config = ConfigDict(extra="forbid")

    test_id: str
    test_name: str
    observation_count: int
    latest_date: datetime.date
    latest_status: ResultStatus
    has_history: bool
    unit_consistent: bool


class AnalyticsMeasurementPoint(BaseModel):
    """One verified historical measurement for a test."""

    model_config = ConfigDict(extra="forbid")

    report_id: int
    report_date: datetime.date
    lab_name: str | None = None
    value: float | None = None
    value_canonical: float | None = None
    unit: str
    unit_normalized: str | None = None
    ref_original_text: str
    ref_type: RangeType
    ref_low_canonical: float | None = None
    ref_high_canonical: float | None = None
    status: ResultStatus
    days_since_previous: int | None = None


class LatestVsPreviousComparison(BaseModel):
    """Comparison between latest and immediately preceding measurements."""

    model_config = ConfigDict(extra="forbid")

    latest_date: datetime.date
    previous_date: datetime.date
    days_between: int
    unit: str | None = None
    latest_value: float | None = None
    previous_value: float | None = None
    absolute_difference: float | None = None
    percent_difference: float | None = None
    comparable: bool
    incomparable_reason: str | None = None


class TransitionSummaryItem(BaseModel):
    """Derived status transition record between consecutive comparable reports."""

    model_config = ConfigDict(extra="forbid")

    report_id: int
    previous_report_id: int
    label: str
    previous_status: ResultStatus
    current_status: ResultStatus
    absolute_change: float | None = None
    percent_change: float | None = None
    range_differs: bool


class DerivedProfileSummary(BaseModel):
    """Derived longitudinal profile separated from raw measurements."""

    model_config = ConfigDict(extra="forbid")

    times_seen: int
    times_abnormal: int
    baseline_value_canonical: float | None = None
    current_status: ResultStatus
    streak_length: int
    watch_state: str


class TestAnalyticsData(BaseModel):
    """Complete longitudinal analytics response for one laboratory test."""

    model_config = ConfigDict(extra="forbid")

    test_id: str
    test_name: str
    measurements: list[AnalyticsMeasurementPoint] = Field(default_factory=list)
    comparison: LatestVsPreviousComparison | None = None
    unit_mismatch: bool = False
    canonical_units_seen: list[str] = Field(default_factory=list)
    missing_history: bool = True
    irregular_intervals: bool = False
    derived_profile: DerivedProfileSummary | None = None
    transitions: list[TransitionSummaryItem] = Field(default_factory=list)
    disclaimer: str = ANALYTICS_DISCLAIMER
