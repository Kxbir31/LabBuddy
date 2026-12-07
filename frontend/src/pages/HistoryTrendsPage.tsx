import { useEffect, useState } from "react";
import { apiFetch } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { PageHeader } from "../components/PageHeader";
import { EmptyState, ErrorState, LoadingState, MedicalDisclaimer } from "../components/States";
import { StatusChip } from "../components/StatusChip";
import { TrendChart } from "../components/TrendChart";
import type {
  ReportSummaryItem,
  ReportListData,
  TestAnalyticsData,
  TrackedTestSummary,
} from "../types/api";

interface HistoryTrendsPageProps {
  selectedTestId: string | null;
  onSelectTest: (testId: string | null) => void;
  onNavigate: (route: NavRoute) => void;
}

export function HistoryTrendsPage({
  selectedTestId,
  onSelectTest,
  onNavigate,
}: HistoryTrendsPageProps) {
  const [tests, setTests] = useState<TrackedTestSummary[]>([]);
  const [reports, setReports] = useState<ReportSummaryItem[]>([]);
  const [analytics, setAnalytics] = useState<TestAnalyticsData | null>(null);
  const [startDate, setStartDate] = useState("");
  const [endDate, setEndDate] = useState("");
  const [loading, setLoading] = useState(true);
  const [loadingChart, setLoadingChart] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function loadTestDetail(testId: string, start = startDate, end = endDate) {
    setLoadingChart(true);
    setError(null);
    try {
      const qs = new URLSearchParams();
      if (start) qs.set("start_date", start);
      if (end) qs.set("end_date", end);
      const suffix = qs.toString() ? `?${qs.toString()}` : "";
      const data = await apiFetch<TestAnalyticsData>(
        `/api/v1/analytics/tests/${encodeURIComponent(testId)}${suffix}`
      );
      setAnalytics(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load trend details.");
    } finally {
      setLoadingChart(false);
    }
  }

  async function loadInitial() {
    setLoading(true);
    setError(null);
    try {
      const [testList, reportList] = await Promise.all([
        apiFetch<TrackedTestSummary[]>("/api/v1/analytics/tests"),
        apiFetch<ReportListData>("/api/v1/reports?page=1&page_size=20"),
      ]);
      setTests(testList);
      setReports(reportList.items);
      const activeTest =
        selectedTestId && testList.some((t) => t.test_id === selectedTestId)
          ? selectedTestId
          : testList[0]?.test_id ?? null;
      onSelectTest(activeTest);
      if (activeTest) {
        await loadTestDetail(activeTest);
      } else {
        setAnalytics(null);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load history.");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void loadInitial();
  }, []);

  return (
    <div className="space-y-6">
      <PageHeader
        title="History & Trends"
        subtitle="Explore longitudinal laboratory measurements across your uploaded reports without mixing incompatible units."
      />

      {loading ? <LoadingState /> : null}
      {error ? <ErrorState message={error} onRetry={() => void loadInitial()} /> : null}

      {!loading && tests.length === 0 ? (
        <EmptyState
          title="No longitudinal measurements yet"
          description="Upload at least one digital laboratory PDF to begin tracking tests over time."
          action={<Button onClick={() => onNavigate("upload")}>Upload Report</Button>}
        />
      ) : null}

      {!loading && tests.length > 0 ? (
        <div className="space-y-6">
          {/* Controls */}
          <Card padding="md">
            <div className="grid grid-cols-1 sm:grid-cols-4 gap-4 items-end">
              <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)] sm:col-span-2">
                <span>Tracked Laboratory Test</span>
                <select
                  value={selectedTestId ?? ""}
                  onChange={(e) => {
                    const tid = e.target.value;
                    onSelectTest(tid);
                    void loadTestDetail(tid);
                  }}
                  className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3.5 py-2 text-sm text-[var(--text-primary)]"
                >
                  {tests.map((t) => (
                    <option key={t.test_id} value={t.test_id}>
                      {t.test_name} ({t.observation_count} obs · {t.latest_status})
                    </option>
                  ))}
                </select>
              </label>

              <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
                <span>From Date</span>
                <input
                  type="date"
                  value={startDate}
                  onChange={(e) => setStartDate(e.target.value)}
                  className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3 py-2 text-sm text-[var(--text-primary)]"
                />
              </label>

              <div className="flex items-end gap-2">
                <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)] flex-1">
                  <span>To Date</span>
                  <input
                    type="date"
                    value={endDate}
                    onChange={(e) => setEndDate(e.target.value)}
                    className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3 py-2 text-sm text-[var(--text-primary)]"
                  />
                </label>
                <Button
                  size="md"
                  variant="secondary"
                  onClick={() => {
                    if (selectedTestId) void loadTestDetail(selectedTestId);
                  }}
                >
                  Apply
                </Button>
              </div>
            </div>
          </Card>

          {loadingChart ? <LoadingState message="Updating trend chart..." /> : null}

          {!loadingChart && analytics ? (
            <>
              <Card padding="lg" className="space-y-4">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h2 className="text-xl font-display font-medium m-0">
                    {analytics.test_name}
                    {analytics.canonical_units_seen[0]
                      ? ` (${analytics.canonical_units_seen[0]})`
                      : ""}
                  </h2>
                  <span className="text-xs text-[var(--text-secondary)] tabular-nums">
                    {analytics.measurements.length} observation(s)
                  </span>
                </div>

                <TrendChart
                  testName={analytics.test_name}
                  unit={analytics.canonical_units_seen[0] ?? null}
                  points={analytics.measurements}
                  unitMismatch={analytics.unit_mismatch}
                />

                {analytics.derived_profile ? (
                  <p className="text-xs text-[var(--text-secondary)] m-0 pt-2 border-t border-[var(--border-subtle)]">
                    Seen {analytics.derived_profile.times_seen} time(s),{" "}
                    {analytics.derived_profile.times_abnormal} abnormal · Watch state:{" "}
                    {analytics.derived_profile.watch_state.replace(/_/g, " ")}
                  </p>
                ) : null}
              </Card>

              {/* Comparisons Table */}
              <Card padding="md" className="space-y-3">
                <h3 className="text-lg font-display font-medium m-0">
                  Latest vs. Previous Comparison
                </h3>
                {!analytics.comparison && analytics.transitions.length === 0 ? (
                  <p className="text-sm text-[var(--text-secondary)] m-0">
                    At least two comparable observations are needed to compute longitudinal changes.
                  </p>
                ) : (
                  <div className="overflow-x-auto">
                    <table className="w-full border-collapse text-left text-sm">
                      <thead>
                        <tr className="border-b border-[var(--border-subtle)] text-xs text-[var(--text-secondary)] uppercase">
                          <th className="py-2 pr-3">Period</th>
                          <th className="py-2 px-3 text-right">Previous</th>
                          <th className="py-2 px-3 text-right">Current</th>
                          <th className="py-2 px-3 text-right">Absolute Change</th>
                          <th className="py-2 px-3 text-right">% Change</th>
                          <th className="py-2 pl-3">Status</th>
                        </tr>
                      </thead>
                      <tbody>
                        {analytics.comparison ? (
                          <tr className="border-b border-[var(--border-subtle)] last:border-b-0">
                            <td className="py-2.5 pr-3 text-xs text-[var(--text-secondary)] tabular-nums">
                              {analytics.comparison.previous_date} →{" "}
                              {analytics.comparison.latest_date} (
                              {analytics.comparison.days_between}d)
                            </td>
                            <td className="py-2.5 px-3 text-right tabular-nums">
                              {analytics.comparison.previous_value ?? "—"}{" "}
                              {analytics.comparison.unit || ""}
                            </td>
                            <td className="py-2.5 px-3 text-right tabular-nums font-semibold">
                              {analytics.comparison.latest_value ?? "—"}{" "}
                              {analytics.comparison.unit || ""}
                            </td>
                            <td className="py-2.5 px-3 text-right tabular-nums">
                              {analytics.comparison.absolute_difference != null
                                ? `${analytics.comparison.absolute_difference > 0 ? "+" : ""}${analytics.comparison.absolute_difference}`
                                : "—"}
                            </td>
                            <td className="py-2.5 px-3 text-right tabular-nums">
                              {analytics.comparison.percent_difference != null
                                ? `${analytics.comparison.percent_difference > 0 ? "+" : ""}${analytics.comparison.percent_difference}%`
                                : "—"}
                            </td>
                            <td className="py-2.5 pl-3 text-xs">
                              {analytics.comparison.comparable
                                ? "Comparable"
                                : analytics.comparison.incomparable_reason ||
                                  "Not comparable"}
                            </td>
                          </tr>
                        ) : null}
                      </tbody>
                    </table>
                  </div>
                )}
              </Card>
            </>
          ) : null}

          {/* Report Timeline */}
          <Card padding="md" className="space-y-3">
            <h3 className="text-lg font-display font-medium m-0">
              Uploaded Report Timeline
            </h3>
            <div className="space-y-2">
              {reports.map((rep) => (
                <div
                  key={rep.id}
                  className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[var(--border-subtle)] px-3.5 py-2.5 bg-[var(--bg-page)]/50 text-sm"
                >
                  <div>
                    <span className="font-semibold text-[var(--text-primary)]">
                      {rep.report_date}
                    </span>{" "}
                    <span className="text-[var(--text-secondary)]">— {rep.file_name}</span>
                  </div>
                  <div className="flex items-center gap-2 text-xs text-[var(--text-secondary)] tabular-nums">
                    <span>{rep.result_count} tests</span>
                    {rep.abnormal_count > 0 ? (
                      <StatusChip status="HIGH" label={`${rep.abnormal_count} abnormal`} />
                    ) : (
                      <StatusChip status="NORMAL" label="All normal" />
                    )}
                  </div>
                </div>
              ))}
            </div>
          </Card>
        </div>
      ) : null}

      <MedicalDisclaimer />
    </div>
  );
}
