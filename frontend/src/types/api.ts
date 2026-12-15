export type ResultStatus = "HIGH" | "LOW" | "NORMAL" | "UNKNOWN";

export interface ApiEnvelope<T> {
  success: boolean;
  data: T | null;
  message?: string | null;
  error?: { code?: string; detail?: string } | null;
}

export interface UserPublic {
  id: string;
  email: string;
  full_name: string;
  is_active: boolean;
  created_at: string;
}

export interface AuthTokenData {
  access_token: string;
  expires_at: string;
  user: UserPublic;
}

export interface HealthData {
  status: string;
  database: string;
  chat_database?: string;
  environment: string;
  app_name: string;
  version: string;
  ai_configured: boolean;
}

export interface DashboardResultItem {
  test_id: string | null;
  test_name: string;
  value_text: string;
  unit: string;
  ref_original_text: string | null;
  status: ResultStatus;
  report_date: string;
}

export interface DashboardTrendObservation {
  report_id: number;
  file_name: string | null;
  report_date: string;
  value: number;
  value_canonical: number;
  unit: string;
  unit_normalized: string | null;
  ref_original_text: string;
  ref_low_canonical: number | null;
  ref_high_canonical: number | null;
  status: ResultStatus;
}

export interface TrendSummaryItem {
  test_id: string;
  test_name: string;
  times_seen: number;
  current_status: ResultStatus;
  watch_state: string;
  latest_date: string | null;
  has_stale_explanation: boolean;
  latest_value: number | null;
  latest_value_text: string;
  previous_value: number | null;
  previous_date: string | null;
  unit: string;
  canonical_unit: string | null;
  ref_original_text: string;
  ref_low: number | null;
  ref_high: number | null;
  reference_range_consistent: boolean;
  unit_mismatch: boolean;
  comparable_change: boolean;
  absolute_change: number | null;
  percent_change: number | null;
  lowest_value: number | null;
  highest_value: number | null;
  priority_rank: number;
  observations: DashboardTrendObservation[];
}

export interface DashboardData {
  total_reports: number;
  latest_report_date: string | null;
  tracked_tests_count: number;
  explanations_total: number;
  explanations_stale: number;
  high_results: DashboardResultItem[];
  low_results: DashboardResultItem[];
  other_results: DashboardResultItem[];
  normal_results: DashboardResultItem[];
  available_trends: TrendSummaryItem[];
}

export interface ReportSummaryItem {
  id: number;
  file_name: string;
  report_date: string;
  lab_name: string | null;
  processing_status?: string;
  result_count: number;
  verified_count?: number;
  needs_review_count?: number;
  unparsed_row_count?: number;
  abnormal_count: number;
  unknown_count?: number;
  is_excluded: boolean;
}

export interface ReportListData {
  items: ReportSummaryItem[];
  total: number;
  page: number;
  page_size: number;
}

export interface ReportUploadData {
  report: ReportSummaryItem;
  processing_status: string;
  extracted_count: number;
  unparsed_row_count: number;
}

export interface LabResultViewerItem {
  id: number;
  report_id: number;
  report_date: string;
  original_name: string;
  test_id: string | null;
  display_name: string;
  value: number | null;
  value_text: string;
  unit: string;
  unit_normalized: string | null;
  value_canonical: number | null;
  ref_original_text: string;
  status: ResultStatus;
  lab_flag: string;
  is_lab_critical: boolean;
  parse_status?: "VERIFIED" | "NEEDS_REVIEW";
  review_reasons?: string[];
  has_history: boolean;
  history_count: number;
  derived_watch_state: string | null;
  derived_streak_length: number | null;
}

export interface ReportDetailData {
  report: ReportSummaryItem;
  extracted_results: LabResultViewerItem[];
}

export interface ReportExplanationListItem {
  report_id: number;
  report_label: string;
  file_name: string;
  report_date: string;
  lab_name: string | null;
  is_excluded: boolean;
  verified_test_count: number;
  abnormal_count: number;
  high_count: number;
  low_count: number;
  has_explanation: boolean;
  latest_source: string | null;
  latest_is_stale: boolean;
}

export interface ReportExplanationView {
  id: number;
  report_id: number;
  report_label: string;
  summary_text: string;
  source: string;
  retried: boolean;
  validation_status: string;
  warnings: Array<{ test_id?: string; severity?: string; category?: string; message: string }>;
  patient_limitations: string[];
  findings: Array<{ test_id: string; narrative: string }>;
  report_ids: number[];
  is_stale: boolean;
  created_at: string;
  disclaimer: string;
}

export interface ReportFindingItem {
  test_id: string | null;
  test_name: string;
  value: number | null;
  value_text: string;
  unit: string;
  ref_original_text: string;
  status: ResultStatus;
  is_lab_critical: boolean;
  narrative?: string | null;
  previous_value?: number | null;
  previous_date?: string | null;
  trend_label?: string | null;
}

export interface ReportAnalysisDetailData {
  report_id: number;
  report_label: string;
  file_name: string;
  report_date: string;
  lab_name: string | null;
  is_excluded: boolean;
  high_findings: ReportFindingItem[];
  low_findings: ReportFindingItem[];
  other_findings: ReportFindingItem[];
  normal_findings: ReportFindingItem[];
  latest_explanation: ReportExplanationView | null;
  explanation_history: ReportExplanationView[];
  disclaimer: string;
}

export interface TrackedTestSummary {
  test_id: string;
  test_name: string;
  observation_count: number;
  latest_date: string;
  latest_status: ResultStatus;
  has_history: boolean;
  unit_consistent: boolean;
}

export interface TestMeasurementPoint {
  report_id: number;
  report_date: string;
  lab_name: string | null;
  value: number | null;
  value_canonical: number | null;
  unit: string;
  unit_normalized: string | null;
  ref_original_text: string;
  ref_low_canonical: number | null;
  ref_high_canonical: number | null;
  status: ResultStatus;
}

export interface LatestVsPreviousComparison {
  latest_date: string;
  previous_date: string;
  days_between: number;
  unit: string | null;
  latest_value: number | null;
  previous_value: number | null;
  absolute_difference: number | null;
  percent_difference: number | null;
  comparable: boolean;
  incomparable_reason: string | null;
}

export interface TransitionSummaryItem {
  report_id: number;
  previous_report_id: number;
  label: string;
  previous_status: ResultStatus;
  current_status: ResultStatus;
  absolute_change: number | null;
  percent_change: number | null;
  range_differs: boolean;
}

export interface DerivedProfileSummary {
  times_seen: number;
  times_abnormal: number;
  baseline_value_canonical: number | null;
  current_status: ResultStatus;
  streak_length: number;
  watch_state: string;
}

export interface TestAnalyticsData {
  test_id: string;
  test_name: string;
  measurements: TestMeasurementPoint[];
  comparison: LatestVsPreviousComparison | null;
  unit_mismatch: boolean;
  canonical_units_seen: string[];
  missing_history: boolean;
  irregular_intervals: boolean;
  derived_profile: DerivedProfileSummary | null;
  transitions: TransitionSummaryItem[];
  disclaimer: string;
}

export interface UserDataResetData {
  reset_completed: boolean;
  account_retained: boolean;
  other_sessions_revoked: boolean;
}

export interface RegistryParameterOption {
  parameter_id: string;
  canonical_name: string;
  category: string;
  canonical_unit: string;
  aliases: string[];
  supported_units: string[];
}

export interface ReviewQueueItemView {
  report_id: number;
  report_date: string;
  file_name: string;
  lab_name: string | null;
  processing_status: string;
  result_id: number;
  original_name: string;
  parameter_id: string | null;
  canonical_name: string | null;
  value: number | null;
  value_text: string;
  unit: string;
  ref_original_text: string;
  status: ResultStatus;
  lab_flag: string;
  parse_status: "VERIFIED" | "NEEDS_REVIEW";
  review_reasons: string[];
  source_page: number;
  source_position: number;
  source_method: string;
  source_raw_text: string;
  can_confirm_parameter: boolean;
  suggested_parameters: RegistryParameterOption[];
}

export interface ReviewQueueData {
  items: ReviewQueueItemView[];
  pagination: {
    page: number;
    page_size: number;
    total: number;
    total_pages: number;
  };
  reports_needing_review: number;
  mappable_count: number;
}

export interface ResultReviewEventView {
  id: number;
  result_id: number;
  report_id: number;
  previous_parameter_id: string | null;
  new_parameter_id: string;
  previous_parse_status: "VERIFIED" | "NEEDS_REVIEW";
  new_parse_status: "VERIFIED" | "NEEDS_REVIEW";
  previous_review_reasons: string[];
  new_review_reasons: string[];
  reviewer_note: string;
  reviewed_at: string;
}

export interface UnparsedRowItem {
  page_number: number;
  position: number;
  method: string;
  raw_text: string;
}

export interface ReportReviewDetailData {
  report: ReportSummaryItem;
  processing_status: string;
  items: ReviewQueueItemView[];
  unparsed_rows: UnparsedRowItem[];
  review_events: ResultReviewEventView[];
}

export interface ConfirmParameterResponseData {
  result: LabResultViewerItem;
  review_event: ResultReviewEventView;
  processing_status: string;
}

export interface ChatSessionSummary {
  session_id: string;
  updated_at: string;
  message_count: number;
  preview: string;
}

export interface ChatMessageItem {
  role: "user" | "assistant";
  content: string;
  timestamp: string;
}

export interface ChatSessionDetailData {
  session_id: string;
  messages: ChatMessageItem[];
}

export interface ToolProvenanceItem {
  tool_name: string;
  arguments: Record<string, unknown>;
}

export interface ChatMessageResponseData {
  session_id: string;
  reply: string;
  grounding_status: string;
  grounding_warnings: string[];
  tool_provenance: ToolProvenanceItem[];
  limitations: string[];
  timestamp: string;
}
