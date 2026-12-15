import { useEffect, useState } from "react";
import { AlertTriangle, CheckCircle2, ClipboardCheck, History, Search } from "lucide-react";
import { apiFetch } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { PageHeader } from "../components/PageHeader";
import { EmptyState, ErrorState, LoadingState } from "../components/States";
import type {
  ConfirmParameterResponseData,
  RegistryParameterOption,
  ReportReviewDetailData,
  ReviewQueueData,
  ReviewQueueItemView,
} from "../types/api";

interface ReviewQueuePageProps {
  selectedReportId: number | null;
  onSelectReport: (reportId: number | null) => void;
  onNavigate: (route: NavRoute) => void;
}

export function ReviewQueuePage({
  selectedReportId,
  onSelectReport,
  onNavigate,
}: ReviewQueuePageProps) {
  const [queue, setQueue] = useState<ReviewQueueData | null>(null);
  const [reportDetail, setReportDetail] = useState<ReportReviewDetailData | null>(null);
  const [searchQuery, setSearchQuery] = useState("");
  const [searchResults, setSearchResults] = useState<RegistryParameterOption[]>([]);
  const [selectedParamByResult, setSelectedParamByResult] = useState<Record<number, string>>({});
  const [noteByResult, setNoteByResult] = useState<Record<number, string>>({});
  const [submittingId, setSubmittingId] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [feedback, setFeedback] = useState<string | null>(null);

  async function loadQueue(reportFilter: number | null) {
    setLoading(true);
    setError(null);
    try {
      const queueUrl =
        reportFilter !== null
          ? `/api/v1/reports/review/queue?report_id=${reportFilter}&page=1&page_size=50`
          : "/api/v1/reports/review/queue?page=1&page_size=50";
      const data = await apiFetch<ReviewQueueData>(queueUrl);
      setQueue(data);
      if (reportFilter !== null) {
        const detail = await apiFetch<ReportReviewDetailData>(
          `/api/v1/reports/${reportFilter}/review`
        );
        setReportDetail(detail);
      } else {
        setReportDetail(null);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load review queue.");
    } finally {
      setLoading(false);
    }
  }

  async function runParameterSearch(q: string) {
    try {
      const results = await apiFetch<RegistryParameterOption[]>(
        `/api/v1/reports/parameters/search?q=${encodeURIComponent(q)}&limit=30`
      );
      setSearchResults(results);
    } catch {
      setSearchResults([]);
    }
  }

  useEffect(() => {
    void loadQueue(selectedReportId);
    void runParameterSearch("");
  }, [selectedReportId]);

  function getSelectedOption(item: ReviewQueueItemView): RegistryParameterOption | undefined {
    const chosenId = selectedParamByResult[item.result_id];
    if (!chosenId) return undefined;
    return (
      item.suggested_parameters.find((p) => p.parameter_id === chosenId) ||
      searchResults.find((p) => p.parameter_id === chosenId)
    );
  }

  function hasCompatibleUnit(item: ReviewQueueItemView, option: RegistryParameterOption): boolean {
    if (!item.unit.trim()) return false;
    const norm = (s: string) => s.trim().toLowerCase().replace(/\s+/g, "");
    const target = norm(item.unit);
    return option.supported_units.some((u) => norm(u) === target);
  }

  async function handleConfirm(item: ReviewQueueItemView) {
    const paramId = selectedParamByResult[item.result_id];
    if (!paramId) return;
    setSubmittingId(item.result_id);
    setError(null);
    setFeedback(null);
    try {
      const res = await apiFetch<ConfirmParameterResponseData>(
        `/api/v1/reports/${item.report_id}/results/${item.result_id}/resolve`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            parameter_id: paramId,
            reviewer_note: noteByResult[item.result_id] || "",
          }),
        }
      );
      setFeedback(
        `Confirmed "${item.original_name}" -> ${res.review_event.new_parameter_id} (${res.review_event.new_parse_status}). Report status: ${res.processing_status}.`
      );
      await loadQueue(selectedReportId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to confirm parameter mapping.");
    } finally {
      setSubmittingId(null);
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="Human Review & Parameter Resolution"
        subtitle="Explicitly confirm canonical parameter identities for unresolved results. Original extracted values and units remain immutable."
        actions={
          <div className="flex items-center gap-2">
            {selectedReportId !== null ? (
              <Button variant="secondary" onClick={() => onSelectReport(null)}>
                Show All Reports
              </Button>
            ) : null}
            <Button variant="ghost" onClick={() => onNavigate("reports")}>
              Back to Reports
            </Button>
          </div>
        }
      />

      {queue ? (
        <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
          <Card>
            <div className="text-xs font-medium text-[var(--text-secondary)]">Reports Needing Review</div>
            <div className="text-2xl font-semibold text-[var(--text-primary)] mt-1 tabular-nums">
              {queue.reports_needing_review}
            </div>
          </Card>
          <Card>
            <div className="text-xs font-medium text-[var(--text-secondary)]">Unresolved Result Rows</div>
            <div className="text-2xl font-semibold text-[var(--text-primary)] mt-1 tabular-nums">
              {queue.pagination.total}
            </div>
          </Card>
          <Card>
            <div className="text-xs font-medium text-[var(--text-secondary)]">Awaiting Parameter Confirmation</div>
            <div className="text-2xl font-semibold text-[var(--accent-text)] mt-1 tabular-nums">
              {queue.mappable_count}
            </div>
          </Card>
        </div>
      ) : null}

      {feedback ? (
        <Card className="border-[#C5D8C9] bg-[var(--status-normal-bg)]">
          <div className="flex items-center gap-2 text-sm text-[var(--status-normal-text)]">
            <CheckCircle2 className="w-4 h-4 shrink-0" />
            <span>{feedback}</span>
          </div>
        </Card>
      ) : null}

      {error ? <ErrorState message={error} onRetry={() => void loadQueue(selectedReportId)} /> : null}

      {selectedReportId !== null ? (
        <Card className="border-[var(--accent-border)] bg-[var(--accent-surface)]/45">
          <div className="flex flex-wrap items-center justify-between gap-2 text-xs text-[var(--text-primary)]">
            <span>
              Filtered to{" "}
              <strong>
                {reportDetail ? `${reportDetail.report.file_name} (Report #${selectedReportId})` : `Report #${selectedReportId}`}
              </strong>
            </span>
            <Button size="sm" variant="ghost" onClick={() => onSelectReport(null)}>
              Clear Report Filter
            </Button>
          </div>
        </Card>
      ) : null}

      {reportDetail && reportDetail.unparsed_rows.length > 0 ? (
        <Card className="border-[#E6CE9E] bg-[var(--status-borderline-bg)]">
          <div className="flex items-start gap-2.5 text-sm text-[var(--status-borderline-text)]">
            <AlertTriangle className="w-4 h-4 shrink-0 mt-0.5" />
            <div>
              <div className="font-semibold">
                {reportDetail.unparsed_rows.length} unparsed extraction row(s) in {reportDetail.report.file_name}
              </div>
              <div className="text-xs mt-1">
                Report status ({reportDetail.processing_status}) remains needs_review even after parameter identities are confirmed until unparsed rows are addressed.
              </div>
            </div>
          </div>
        </Card>
      ) : null}

      <Card>
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 mb-4">
          <div className="text-sm font-semibold text-[var(--text-primary)]">
            Search Canonical Parameter Registry
          </div>
          <div className="flex items-center gap-2">
            <Search className="w-4 h-4 text-[var(--text-secondary)]" />
            <input
              type="text"
              value={searchQuery}
              onChange={(e) => {
                setSearchQuery(e.target.value);
                void runParameterSearch(e.target.value);
              }}
              placeholder="Filter registry by name, ID, or alias..."
              className="px-3 py-1.5 text-sm rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-primary)] w-64"
            />
          </div>
        </div>
      </Card>

      {loading ? (
        <LoadingState message="Loading unresolved laboratory results..." />
      ) : error ? null : !queue || queue.items.length === 0 ? (
        <EmptyState
          title="No unresolved results"
          description="All extracted laboratory results in this scope are verified."
          action={<Button onClick={() => onNavigate("reports")}>View Lab Reports</Button>}
        />
      ) : (
        <div className="space-y-4">
          {queue.items.map((item) => {
            const selectedOption = getSelectedOption(item);
            const unitOk = selectedOption ? hasCompatibleUnit(item, selectedOption) : true;
            const options = [
              ...item.suggested_parameters,
              ...searchResults.filter(
                (sr) => !item.suggested_parameters.some((sp) => sp.parameter_id === sr.parameter_id)
              ),
            ];
            return (
              <Card key={item.result_id} className="space-y-3">
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div>
                    <div className="text-base font-semibold text-[var(--text-primary)]">
                      {item.original_name}
                    </div>
                    <div className="text-xs text-[var(--text-secondary)] mt-0.5">
                      {item.file_name} ({item.report_date}) • Page {item.source_page}, Row {item.source_position} ({item.source_method})
                    </div>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className="px-2.5 py-0.5 rounded-full text-xs font-medium border bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)] border-[#E6CE9E]">
                      {item.can_confirm_parameter
                        ? "Parameter Confirmation Needed"
                        : "Identity Known — Validation Issues Remain"}
                    </span>
                    <Button
                      size="sm"
                      variant="ghost"
                      onClick={() => onSelectReport(item.report_id)}
                    >
                      Filter Report
                    </Button>
                  </div>
                </div>

                <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-sm bg-[var(--bg-page)] p-3 rounded-lg">
                  <div>
                    <div className="text-xs text-[var(--text-secondary)]">Extracted Value</div>
                    <div className="font-medium tabular-nums">
                      {item.value_text} {item.unit}
                    </div>
                  </div>
                  <div>
                    <div className="text-xs text-[var(--text-secondary)]">Reference Range</div>
                    <div className="font-medium">{item.ref_original_text || "—"}</div>
                  </div>
                  <div>
                    <div className="text-xs text-[var(--text-secondary)]">Current Parameter</div>
                    <div className="font-medium">{item.parameter_id || "Unmapped"}</div>
                  </div>
                  <div>
                    <div className="text-xs text-[var(--text-secondary)]">Review Reasons</div>
                    <div className="text-xs font-medium text-[var(--status-borderline-text)]">
                      {item.review_reasons.join(", ")}
                    </div>
                  </div>
                </div>

                {item.can_confirm_parameter ? (
                  <div className="space-y-2 pt-1">
                    <div className="flex flex-col sm:flex-row gap-2">
                      <select
                        value={selectedParamByResult[item.result_id] || ""}
                        onChange={(e) =>
                          setSelectedParamByResult((prev) => ({
                            ...prev,
                            [item.result_id]: e.target.value,
                          }))
                        }
                        className="flex-1 px-3 py-2 text-sm rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-primary)]"
                      >
                        <option value="">Select canonical parameter (never auto-confirmed)...</option>
                        {options.map((opt) => (
                          <option key={opt.parameter_id} value={opt.parameter_id}>
                            {opt.canonical_name} [{opt.parameter_id}] — {opt.category} ({opt.canonical_unit})
                          </option>
                        ))}
                      </select>
                      <input
                        type="text"
                        value={noteByResult[item.result_id] || ""}
                        onChange={(e) =>
                          setNoteByResult((prev) => ({
                            ...prev,
                            [item.result_id]: e.target.value,
                          }))
                        }
                        placeholder="Optional reviewer note..."
                        className="sm:w-64 px-3 py-2 text-sm rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-primary)]"
                      />
                      <Button
                        disabled={!selectedParamByResult[item.result_id] || submittingId === item.result_id}
                        onClick={() => void handleConfirm(item)}
                      >
                        <ClipboardCheck className="w-4 h-4 mr-1.5" />
                        {submittingId === item.result_id ? "Confirming..." : "Confirm Mapping"}
                      </Button>
                    </div>
                    {selectedOption && !unitOk ? (
                      <div className="text-xs text-[var(--status-borderline-text)]">
                        Warning: Printed unit &quot;{item.unit || "(none)"}&quot; has no conversion rule for {selectedOption.canonical_name} (supported: {selectedOption.supported_units.join(", ") || "none"}). Result will remain NEEDS_REVIEW after confirmation.
                      </div>
                    ) : null}
                  </div>
                ) : (
                  <div className="text-xs text-[var(--text-secondary)]">
                    Parameter identity ({item.parameter_id}) is already established. Remaining issues ({item.review_reasons.join(", ")}) cannot be resolved by parameter mapping.
                  </div>
                )}
              </Card>
            );
          })}
        </div>
      )}

      {reportDetail && reportDetail.review_events.length > 0 ? (
        <Card>
          <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)] mb-3">
            <History className="w-4 h-4" />
            <span>Audit History ({reportDetail.review_events.length})</span>
          </div>
          <div className="space-y-2 text-xs">
            {reportDetail.review_events.map((ev) => (
              <div
                key={ev.id}
                className="flex flex-wrap items-center justify-between gap-2 p-2.5 rounded-lg bg-[var(--bg-page)] border border-[var(--border-subtle)]"
              >
                <div>
                  <span className="font-semibold">Result #{ev.result_id}</span>:{" "}
                  {ev.previous_parameter_id || "NULL"} →{" "}
                  <span className="font-semibold">{ev.new_parameter_id}</span> ({ev.previous_parse_status} → {ev.new_parse_status})
                  {ev.reviewer_note ? ` — "${ev.reviewer_note}"` : ""}
                </div>
                <div className="text-[var(--text-secondary)] tabular-nums">{ev.reviewed_at}</div>
              </div>
            ))}
          </div>
        </Card>
      ) : null}
    </div>
  );
}
