import { useEffect, useState } from "react";
import { ClipboardCheck, Sparkles, Trash2, UploadCloud } from "lucide-react";
import { apiFetch } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { PageHeader } from "../components/PageHeader";
import { ResultTable } from "../components/ResultTable";
import { EmptyState, ErrorState, LoadingState, MedicalDisclaimer } from "../components/States";
import type { ReportDetailData, ReportListData, ReportSummaryItem } from "../types/api";

interface ReportsPageProps {
  selectedReportId: number | null;
  onSelectReport: (reportId: number | null) => void;
  onNavigate: (route: NavRoute) => void;
  onOpenExplanations: (reportId: number) => void;
}

export function ReportsPage({
  selectedReportId,
  onSelectReport,
  onNavigate,
  onOpenExplanations,
}: ReportsPageProps) {
  const [reports, setReports] = useState<ReportSummaryItem[]>([]);
  const [detail, setDetail] = useState<ReportDetailData | null>(null);
  const [loadingList, setLoadingList] = useState(true);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [confirmDeleteId, setConfirmDeleteId] = useState<number | null>(null);

  async function loadList(preferredId?: number | null) {
    setLoadingList(true);
    setError(null);
    try {
      const data = await apiFetch<ReportListData>("/api/v1/reports?page=1&page_size=50");
      setReports(data.items);
      const targetId =
        preferredId && data.items.some((r) => r.id === preferredId)
          ? preferredId
          : data.items[0]?.id ?? null;
      onSelectReport(targetId);
      if (targetId !== null) {
        await loadDetail(targetId);
      } else {
        setDetail(null);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load reports.");
    } finally {
      setLoadingList(false);
    }
  }

  async function loadDetail(reportId: number) {
    setLoadingDetail(true);
    try {
      const data = await apiFetch<ReportDetailData>(`/api/v1/reports/${reportId}`);
      setDetail(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load report details.");
    } finally {
      setLoadingDetail(false);
    }
  }

  useEffect(() => {
    void loadList(selectedReportId);
  }, []);

  async function handleToggleExclude(rep: ReportSummaryItem) {
    try {
      await apiFetch(`/api/v1/reports/${rep.id}/exclude`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ excluded: !rep.is_excluded }),
      });
      await loadList(rep.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to update report.");
    }
  }

  async function handleDelete(reportId: number) {
    try {
      await apiFetch(`/api/v1/reports/${reportId}`, { method: "DELETE" });
      setConfirmDeleteId(null);
      await loadList(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete report.");
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="Lab Reports & Results"
        subtitle="Inspect uploaded laboratory reports, distinguish verified measurements from items needing review, and manage inclusion in longitudinal tracking."
        actions={
          <Button onClick={() => onNavigate("upload")}>
            <UploadCloud className="w-4 h-4" aria-hidden="true" />
            <span>Upload Report</span>
          </Button>
        }
      />

      {loadingList ? <LoadingState /> : null}
      {error ? <ErrorState message={error} onRetry={() => void loadList(selectedReportId)} /> : null}

      {!loadingList && reports.length === 0 ? (
        <EmptyState
          title="No laboratory reports uploaded yet"
          description="Upload a digital laboratory PDF to view structured measurements and generate report-level explanations."
          action={<Button onClick={() => onNavigate("upload")}>Upload Report</Button>}
        />
      ) : null}

      {!loadingList && reports.length > 0 ? (
        <div className="space-y-6">
          {/* Reports List */}
          <Card padding="md" className="space-y-3">
            <h2 className="text-lg font-display font-medium m-0">Uploaded Reports ({reports.length})</h2>
            <div className="overflow-x-auto">
              <table className="w-full border-collapse text-left text-sm">
                <thead>
                  <tr className="border-b border-[var(--border-subtle)] text-xs text-[var(--text-secondary)] uppercase">
                    <th className="py-2 pr-3">File</th>
                    <th className="py-2 px-3">Date</th>
                    <th className="py-2 px-3">Status</th>
                    <th className="py-2 px-3">Observations</th>
                    <th className="py-2 px-3">Tracking</th>
                    <th className="py-2 pl-3 text-right">Actions</th>
                  </tr>
                </thead>
                <tbody>
                  {reports.map((rep) => {
                    const isSelected = selectedReportId === rep.id;
                    const verifiedCount = rep.verified_count ?? 0;
                    const needsReviewCount = rep.needs_review_count ?? 0;
                    const unparsedCount = rep.unparsed_row_count ?? 0;
                    const isNeedsReview =
                      rep.processing_status === "needs_review" ||
                      needsReviewCount > 0 ||
                      unparsedCount > 0;
                    return (
                      <tr
                        key={rep.id}
                        className={`border-b border-[var(--border-subtle)] last:border-b-0 ${
                          isSelected ? "bg-[var(--accent-surface)]/45" : ""
                        }`}
                      >
                        <td className="py-2.5 pr-3 font-medium text-[var(--text-primary)]">
                          <button
                            type="button"
                            onClick={() => {
                              onSelectReport(rep.id);
                              void loadDetail(rep.id);
                            }}
                            className="text-left font-semibold text-[var(--accent-text)] hover:underline cursor-pointer bg-transparent border-0 p-0"
                          >
                            {rep.file_name}
                          </button>
                          <div className="text-xs text-[var(--text-secondary)]">
                            {rep.lab_name || "Laboratory not specified"}
                          </div>
                        </td>
                        <td className="py-2.5 px-3 tabular-nums text-[var(--text-secondary)]">
                          {rep.report_date}
                        </td>
                        <td className="py-2.5 px-3">
                          <span
                            className={`inline-block px-2.5 py-0.5 rounded-full text-xs font-medium border ${
                              isNeedsReview
                                ? "bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)] border-[#E6CE9E]"
                                : "bg-[var(--status-normal-bg)] text-[var(--status-normal-text)] border-[#C5D8C9]"
                            }`}
                          >
                            {isNeedsReview ? "Needs Review" : "Processed"}
                          </span>
                        </td>
                        <td className="py-2.5 px-3 tabular-nums text-xs">
                          <div>
                            <span>{verifiedCount} verified</span> ·{" "}
                            <span>{needsReviewCount} needs review</span>
                          </div>
                          <div className="text-[var(--text-secondary)]">
                            {rep.abnormal_count} abnormal
                            {unparsedCount > 0 ? ` · ${unparsedCount} unparsed` : ""}
                          </div>
                        </td>
                        <td className="py-2.5 px-3">
                          <span
                            className={`inline-block px-2.5 py-0.5 rounded-full text-xs font-medium border ${
                              rep.is_excluded
                                ? "bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)] border-[#E6CE9E]"
                                : "bg-[var(--status-normal-bg)] text-[var(--status-normal-text)] border-[#C5D8C9]"
                            }`}
                          >
                            {rep.is_excluded ? "Excluded" : "Active"}
                          </span>
                        </td>
                        <td className="py-2.5 pl-3">
                          <div className="flex items-center justify-end gap-2">
                            {isNeedsReview ? (
                              <Button
                                size="sm"
                                variant="secondary"
                                onClick={() => {
                                  onSelectReport(rep.id);
                                  onNavigate("review");
                                }}
                              >
                                Review
                              </Button>
                            ) : null}
                            <Button
                              size="sm"
                              variant="secondary"
                              onClick={() => void handleToggleExclude(rep)}
                            >
                              {rep.is_excluded ? "Include" : "Exclude"}
                            </Button>
                            {confirmDeleteId === rep.id ? (
                              <>
                                <Button
                                  size="sm"
                                  variant="danger"
                                  onClick={() => void handleDelete(rep.id)}
                                >
                                  Confirm
                                </Button>
                                <Button
                                  size="sm"
                                  variant="ghost"
                                  onClick={() => setConfirmDeleteId(null)}
                                >
                                  Cancel
                                </Button>
                              </>
                            ) : (
                              <Button
                                size="sm"
                                variant="danger"
                                aria-label={`Delete ${rep.file_name}`}
                                onClick={() => setConfirmDeleteId(rep.id)}
                              >
                                <Trash2 className="w-3.5 h-3.5" aria-hidden="true" />
                              </Button>
                            )}
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </Card>

          {/* Selected Report Detail */}
          {loadingDetail ? <LoadingState message="Loading report measurements..." /> : null}

          {!loadingDetail && detail ? (() => {
            const detailVerified = detail.report.verified_count ?? 0;
            const detailNeedsReview = detail.report.needs_review_count ?? 0;
            const detailUnparsed = detail.report.unparsed_row_count ?? 0;
            const detailRequiresReview =
              detail.report.processing_status === "needs_review" ||
              detailNeedsReview > 0 ||
              detailUnparsed > 0;
            return (
              <Card padding="lg" className="space-y-5">
                <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3 pb-4 border-b border-[var(--border-subtle)]">
                  <div>
                    <h2 className="text-xl font-display font-medium m-0">
                      {detail.report.file_name}
                    </h2>
                    <p className="text-xs text-[var(--text-secondary)] mt-1 mb-0">
                      Report Date: {detail.report.report_date} ·{" "}
                      {detailRequiresReview ? "Needs Review" : "Processed"} ·{" "}
                      {detail.report.is_excluded ? "Excluded from longitudinal tracking" : "Active in tracking"} ·{" "}
                      <span className="tabular-nums">{detailVerified}</span> verified ·{" "}
                      <span className="tabular-nums">{detailNeedsReview}</span> needs review ·{" "}
                      <span className="tabular-nums">{detailUnparsed}</span> unparsed ·{" "}
                      <span className="tabular-nums">{detail.report.abnormal_count}</span> abnormal
                    </p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    {detailRequiresReview ? (
                      <Button
                        variant="secondary"
                        onClick={() => {
                          onSelectReport(detail.report.id);
                          onNavigate("review");
                        }}
                      >
                        <ClipboardCheck className="w-4 h-4" aria-hidden="true" />
                        <span>Review Unresolved Items</span>
                      </Button>
                    ) : null}
                    {!detail.report.is_excluded ? (
                      <Button onClick={() => onOpenExplanations(detail.report.id)}>
                        <Sparkles className="w-4 h-4" aria-hidden="true" />
                        <span>View AI Explanation</span>
                      </Button>
                    ) : null}
                  </div>
                </div>

                {detail.extracted_results.length === 0 ? (
                  <p className="text-sm text-[var(--text-secondary)] m-0">
                    No extracted laboratory measurements were recorded in this report.
                  </p>
                ) : (
                  <ResultTable results={detail.extracted_results} sortAbnormalFirst />
                )}
              </Card>
            );
          })() : null}
        </div>
      ) : null}

      <MedicalDisclaimer />
    </div>
  );
}
