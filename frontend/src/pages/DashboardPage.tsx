import { useEffect, useState } from "react";
import { Activity, AlertTriangle, FileSpreadsheet, FlaskConical, UploadCloud } from "lucide-react";
import { apiFetch } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { MetricCard } from "../components/MetricCard";
import { PageHeader } from "../components/PageHeader";
import { EmptyState, ErrorState, LoadingState, MedicalDisclaimer } from "../components/States";
import { StatusChip } from "../components/StatusChip";
import type { DashboardData, ReportExplanationListItem, UserPublic } from "../types/api";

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
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  async function load() {
    setLoading(true);
    setError(null);
    try {
      const [dash, reps] = await Promise.all([
        apiFetch<DashboardData>("/api/v1/analytics/dashboard"),
        apiFetch<ReportExplanationListItem[]>("/api/v1/explanations/reports"),
      ]);
      setDashboard(dash);
      setRecentReports(reps.slice(0, 5));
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
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
              {/* Abnormal & Recent Measurements */}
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

                <Card padding="md" className="space-y-4">
                  <div className="flex items-center justify-between gap-2">
                    <h2 className="text-lg font-display font-medium m-0">
                      Recent Changes &amp; Tracked Trends
                    </h2>
                    <Button
                      variant="ghost"
                      size="sm"
                      onClick={() => onNavigate("analytics")}
                    >
                      Open History &amp; Trends
                    </Button>
                  </div>
                  {dashboard.available_trends.length === 0 ? (
                    <p className="text-sm text-[var(--text-secondary)] m-0">
                      Upload additional reports to compare values over time.
                    </p>
                  ) : (
                    <div className="space-y-2">
                      {dashboard.available_trends.slice(0, 6).map((t) => (
                        <div
                          key={t.test_id}
                          className="flex items-center justify-between gap-3 rounded-xl border border-[var(--border-subtle)] px-3.5 py-2.5 bg-[var(--bg-page)]/50"
                        >
                          <div>
                            <button
                              type="button"
                              onClick={() => onSelectTest(t.test_id)}
                              className="text-sm font-semibold text-[var(--accent-text)] hover:underline cursor-pointer text-left bg-transparent border-0 p-0"
                            >
                              {t.test_name}
                            </button>
                            <div className="text-xs text-[var(--text-secondary)]">
                              {t.times_seen} observation(s) · {t.watch_state.replace(/_/g, " ")}
                            </div>
                          </div>
                          <StatusChip status={t.current_status} />
                        </div>
                      ))}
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
          )}

          <MedicalDisclaimer />
        </>
      ) : null}
    </div>
  );
}
