import { useEffect, useState } from "react";
import { Activity, AlertTriangle, ClipboardCheck, FileSpreadsheet, FlaskConical, UploadCloud } from "lucide-react";
import { apiFetch } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { EmptyTrendState } from "../components/EmptyTrendState";
import { MetricCard } from "../components/MetricCard";
import { PageHeader } from "../components/PageHeader";
import { EmptyState, ErrorState, LoadingState, MedicalDisclaimer } from "../components/States";
import { StatusChip } from "../components/StatusChip";
import { TrendChartCard } from "../components/TrendChartCard";
import type { DashboardData, ReportExplanationListItem, ReviewQueueData, UserPublic } from "../types/api";

interface DashboardPageProps {
  user: UserPublic;
  onNavigate: (route: NavRoute) => void;
  onSelectReport: (reportId: number, route: NavRoute) => void;
  onSelectTest: (testId: string) => void;
}

export function DashboardPage({
  user,
  onNavigate,
  onSelectReport,
  onSelectTest,
}: DashboardPageProps) {
  const [dashboard, setDashboard] = useState<DashboardData | null>(null);
  const [recentReports, setRecentReports] = useState<ReportExplanationListItem[]>([]);
  const [reviewQueue, setReviewQueue] = useState<ReviewQueueData | null>(null);
  const [showAllTrends, setShowAllTrends] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  async function load() {
    setLoading(true);
    setError(null);
    try {
      const [dash, reps, queue] = await Promise.all([
        apiFetch<DashboardData>("/api/v1/analytics/dashboard"),
        apiFetch<ReportExplanationListItem[]>("/api/v1/explanations/reports"),
        apiFetch<ReviewQueueData>("/api/v1/reports/review/queue?page=1&page_size=1").catch(
          () => null
        ),
      ]);
      setDashboard(dash);
      setRecentReports(reps.slice(0, 5));
      setReviewQueue(queue);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load dashboard.");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void load();
  }, []);

  const abnormalCount =
    (dashboard?.high_results.length ?? 0) + (dashboard?.low_results.length ?? 0);

  return (
    <div className="space-y-6">
      <PageHeader
        title={`Welcome back, ${user.full_name.split(" ")[0] || user.full_name}`}
        subtitle="LabBuddy organizes your verified laboratory measurements, highlights out-of-range findings, and helps you prepare thoughtful questions for your clinician."
        actions={
          <Button onClick={() => onNavigate("upload")}>
            <UploadCloud className="w-4 h-4" aria-hidden="true" />
            <span>Upload Report</span>
          </Button>
        }
      />

      {loading ? <LoadingState /> : null}
      {error ? <ErrorState message={error} onRetry={() => void load()} /> : null}

      {!loading && !error && dashboard ? (
        <>
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
            <MetricCard
              label="Total Reports"
              value={dashboard.total_reports}
              hint={
                dashboard.latest_report_date
                  ? `Latest: ${dashboard.latest_report_date}`
                  : "No reports uploaded yet"
              }
              icon={<FileSpreadsheet className="w-4 h-4" aria-hidden="true" />}
            />
            <MetricCard
              label="Tracked Tests"
              value={dashboard.tracked_tests_count}
              hint="Verified catalog markers"
              icon={<FlaskConical className="w-4 h-4" aria-hidden="true" />}
            />
            <MetricCard
              label="Abnormal Results"
              value={abnormalCount}
              hint={`${dashboard.high_results.length} HIGH · ${dashboard.low_results.length} LOW`}
              icon={<AlertTriangle className="w-4 h-4" aria-hidden="true" />}
            />
            <MetricCard
              label="Saved Explanations"
              value={dashboard.explanations_total}
              hint={
                dashboard.explanations_stale > 0
                  ? `${dashboard.explanations_stale} need refresh`
                  : "All up to date"
              }
              icon={<Activity className="w-4 h-4" aria-hidden="true" />}
            />
          </div>

          {reviewQueue &&
          ((reviewQueue.reports_needing_review ?? 0) > 0 ||
            (reviewQueue.pagination?.total ?? 0) > 0) ? (
            <Card
              padding="md"
              className="border-[#E6CE9E] bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)]"
            >
              <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                <div className="flex items-start gap-2.5 text-sm">
                  <ClipboardCheck className="w-5 h-5 shrink-0 mt-0.5" aria-hidden="true" />
                  <div>
                    <div className="font-semibold">
                      Pending Human Review ({reviewQueue.reports_needing_review} report
                      {reviewQueue.reports_needing_review === 1 ? "" : "s"})
                    </div>
                    <div className="text-xs mt-0.5 tabular-nums">
                      {reviewQueue.pagination.total} unresolved observation(s) ·{" "}
                      {reviewQueue.mappable_count} awaiting parameter confirmation before entering verified longitudinal trends.
                    </div>
                  </div>
                </div>
                <Button size="sm" onClick={() => onNavigate("review")}>
                  Review Unresolved Items
                </Button>
              </div>
            </Card>
          ) : null}

          {dashboard.total_reports === 0 ? (
            <EmptyState
              title="Your laboratory workspace is ready"
              description="Upload a digital laboratory PDF to extract verified results, track trends over time, and generate grounded report-level explanations."
              action={
                <Button onClick={() => onNavigate("upload")}>
                  Upload Your First Report
                </Button>
              }
            />
          ) : (
            <>
              <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
              {/* Current Out-of-Range Findings */}
              <div className="lg:col-span-7 space-y-5">
                <Card padding="md" className="space-y-4">
                  <div className="flex items-center justify-between gap-2">
                    <h2 className="text-lg font-display font-medium m-0">
                      Current Out-of-Range Findings
                    </h2>
                    <span className="text-xs text-[var(--text-secondary)] tabular-nums">
                      {abnormalCount} total
                    </span>
                  </div>

                  {abnormalCount === 0 ? (
                    <p className="text-sm text-[var(--text-secondary)] m-0">
                      No HIGH or LOW results are recorded across your active reports.
                    </p>
                  ) : (
                    <div className="overflow-x-auto">
                      <table className="w-full border-collapse text-left text-sm">
                        <thead>
                          <tr className="border-b border-[var(--border-subtle)] text-xs text-[var(--text-secondary)] uppercase">
                            <th className="py-2 pr-3">Test</th>
                            <th className="py-2 px-3 text-right">Value</th>
                            <th className="py-2 px-3">Reference</th>
                            <th className="py-2 pl-3">Status</th>
                          </tr>
                        </thead>
                        <tbody>
                          {[...dashboard.high_results, ...dashboard.low_results].map(
                            (r, idx) => (
                              <tr
                                key={`${r.test_id || r.test_name}-${idx}`}
                                className="border-b border-[var(--border-subtle)] last:border-b-0"
                              >
                                <td className="py-2.5 pr-3 font-medium text-[var(--text-primary)]">
                                  {r.test_name}
                                </td>
                                <td className="py-2.5 px-3 text-right tabular-nums font-semibold">
                                  {r.value_text} {r.unit}
                                </td>
                                <td className="py-2.5 px-3 text-[var(--text-secondary)] tabular-nums">
                                  {r.ref_original_text || "Not provided"}
                                </td>
                                <td className="py-2.5 pl-3">
                                  <StatusChip status={r.status} />
                                </td>
                              </tr>
                            )
                          )}
                        </tbody>
                      </table>
                    </div>
                  )}
                </Card>
              </div>

              {/* Recent Reports */}
              <div className="lg:col-span-5 space-y-5">
                <Card padding="md" className="space-y-4">
                  <div className="flex items-center justify-between gap-2">
                    <h2 className="text-lg font-display font-medium m-0">
                      Recent Reports
                    </h2>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onNavigate("reports")}
                    >
                      View All
                    </Button>
                  </div>
                  {recentReports.length === 0 ? (
                    <p className="text-sm text-[var(--text-secondary)] m-0">
                      No active reports found.
                    </p>
                  ) : (
                    <div className="space-y-2.5">
                      {recentReports.map((rep) => (
                        <div
                          key={rep.report_id}
                          className="rounded-xl border border-[var(--border-subtle)] p-3.5 bg-[var(--bg-page)]/50 space-y-2"
                        >
                          <div className="flex items-start justify-between gap-2">
                            <div>
                              <div className="text-sm font-semibold text-[var(--text-primary)]">
                                {rep.report_label}
                              </div>
                              <div className="text-xs text-[var(--text-secondary)]">
                                {rep.report_date} · {rep.file_name}
                              </div>
                            </div>
                            <span className="text-xs font-medium text-[var(--text-secondary)] tabular-nums">
                              {rep.verified_test_count} tests
                            </span>
                          </div>
                          <div className="flex flex-wrap gap-2">
                            <Button
                              variant="secondary"
                              size="sm"
                              onClick={() => onSelectReport(rep.report_id, "reports")}
                            >
                              View Results
                            </Button>
                            <Button
                              variant="ghost"
                              size="sm"
                              onClick={() =>
                                onSelectReport(rep.report_id, "explanations")
                              }
                            >
                              {rep.has_explanation ? "View Explanation" : "Explain Report"}
                            </Button>
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </Card>
              </div>
            </div>

            {/* Prominent Longitudinal Dashboard Section: Tracked Test Trends */}
            <section aria-labelledby="tracked-trends-heading" className="space-y-4 pt-2">
              <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-3">
                <div>
                  <h2
                    id="tracked-trends-heading"
                    className="text-xl sm:text-2xl font-display font-medium m-0 text-[var(--text-primary)]"
                  >
                    Tracked Test Trends
                  </h2>
                  <p className="text-sm text-[var(--text-secondary)] mt-1 mb-0">
                    Explore how your laboratory measurements have changed across reports.
                  </p>
                </div>
                <div className="flex flex-wrap items-center gap-2 shrink-0">
                  {dashboard.available_trends.length > 6 ? (
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => setShowAllTrends((v) => !v)}
                    >
                      {showAllTrends
                        ? "Show Prioritized (6)"
                        : `Show All Markers (${dashboard.available_trends.length})`}
                    </Button>
                  ) : null}
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => onNavigate("analytics")}
                  >
                    View All Trends
                  </Button>
                </div>
              </div>

              {dashboard.available_trends.length === 0 ? (
                <EmptyTrendState onUpload={() => onNavigate("upload")} />
              ) : (
                <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-5">
                  {(showAllTrends
                    ? dashboard.available_trends
                    : dashboard.available_trends.slice(0, 6)
                  ).map((item) => (
                    <TrendChartCard
                      key={item.test_id}
                      item={item}
                      onViewHistory={(tid) => onSelectTest(tid)}
                    />
                  ))}
                </div>
              )}
            </section>
            </>
          )}

          <MedicalDisclaimer />
        </>
      ) : null}
    </div>
  );
}
