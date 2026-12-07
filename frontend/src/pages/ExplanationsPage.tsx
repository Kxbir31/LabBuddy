import { useEffect, useState } from "react";
import { RefreshCw, Sparkles } from "lucide-react";
import { apiFetch } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import {
  AbnormalFindingCard,
  AgentStepper,
  ExplanationSection,
  parseReportSummarySections,
} from "../components/ExplanationComponents";
import { MetricCard } from "../components/MetricCard";
import { PageHeader } from "../components/PageHeader";
import { ReportSelector } from "../components/ReportSelector";
import { EmptyState, ErrorState, LoadingState, MedicalDisclaimer } from "../components/States";
import { StatusChip } from "../components/StatusChip";
import type {
  ReportAnalysisDetailData,
  ReportExplanationListItem,
  ReportExplanationView,
} from "../types/api";

interface ExplanationsPageProps {
  selectedReportId: number | null;
  onSelectReport: (reportId: number | null) => void;
  onNavigate: (route: NavRoute) => void;
}

export function ExplanationsPage({
  selectedReportId,
  onSelectReport,
  onNavigate,
}: ExplanationsPageProps) {
  const [reports, setReports] = useState<ReportExplanationListItem[]>([]);
  const [detail, setDetail] = useState<ReportAnalysisDetailData | null>(null);
  const [selectedExpId, setSelectedExpId] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [generating, setGenerating] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  async function loadReportDetail(reportId: number, keepExpId: number | null = null) {
    const data = await apiFetch<ReportAnalysisDetailData>(
      `/api/v1/explanations/reports/${reportId}`
    );
    setDetail(data);
    if (
      keepExpId !== null &&
      data.explanation_history.some((h) => h.id === keepExpId)
    ) {
      setSelectedExpId(keepExpId);
    } else {
      setSelectedExpId(data.latest_explanation?.id ?? null);
    }
  }

  async function loadAll(preferredId?: number | null) {
    setLoading(true);
    setError(null);
    try {
      const list = await apiFetch<ReportExplanationListItem[]>(
        "/api/v1/explanations/reports"
      );
      setReports(list);
      const targetId =
        preferredId && list.some((r) => r.report_id === preferredId)
          ? preferredId
          : list[0]?.report_id ?? null;
      onSelectReport(targetId);
      if (targetId !== null) {
        await loadReportDetail(targetId);
      } else {
        setDetail(null);
      }
    } catch (err) {
      setError(
        err instanceof Error ? err.message : "Failed to load report explanations."
      );
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    void loadAll(selectedReportId);
  }, []);

  async function handleSelectReport(reportId: number) {
    onSelectReport(reportId);
    setNotice(null);
    setError(null);
    try {
      await loadReportDetail(reportId);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load report.");
    }
  }

  async function handleGenerate() {
    if (!detail || generating) return;
    setGenerating(true);
    setError(null);
    setNotice(null);
    try {
      const created = await apiFetch<ReportExplanationView>(
        `/api/v1/reports/${detail.report_id}/explanations/generate`,
        { method: "POST" }
      );
      await loadReportDetail(detail.report_id, created.id);
      setNotice("Report-level explanation generated and verified.");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to generate explanation.");
    } finally {
      setGenerating(false);
    }
  }

  const activeNote: ReportExplanationView | null = detail
    ? detail.explanation_history.find((h) => h.id === selectedExpId) ??
      detail.latest_explanation
    : null;

  const isHistoricalView =
    activeNote &&
    detail?.latest_explanation &&
    activeNote.id !== detail.latest_explanation.id;

  const parsed = activeNote
    ? parseReportSummarySections(activeNote.summary_text)
    : null;

  const abnormalFindings = detail
    ? [...detail.high_findings, ...detail.low_findings]
    : [];

  return (
    <div className="space-y-6">
      <PageHeader
        title="AI Explanations"
        subtitle="Comprehensive, report-level explanations grounded strictly in your verified laboratory measurements."
      />

      {loading ? <LoadingState /> : null}
      {error ? <ErrorState message={error} onRetry={() => void loadAll(selectedReportId)} /> : null}

      {!loading && reports.length === 0 ? (
        <EmptyState
          title="No reports available for explanation"
          description="Upload a digital laboratory PDF first to generate a report-level explanation."
          action={<Button onClick={() => onNavigate("upload")}>Upload Report</Button>}
        />
      ) : null}

      {!loading && detail ? (
        <div className="space-y-6">
          {/* Selector & Header Card */}
          <Card padding="md" className="space-y-4">
            <div className="flex flex-col md:flex-row md:items-end justify-between gap-4">
              <div className="w-full md:max-w-md">
                <ReportSelector
                  reports={reports}
                  selectedReportId={detail.report_id}
                  onChange={(id) => void handleSelectReport(id)}
                />
              </div>

              <div className="flex flex-wrap items-center gap-2">
                {detail.explanation_history.length > 1 ? (
                  <label className="flex flex-col gap-1 text-xs font-medium text-[var(--text-secondary)]">
                    <span>Version History</span>
                    <select
                      value={activeNote?.id ?? ""}
                      onChange={(e) => setSelectedExpId(Number(e.target.value))}
                      className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3 py-2 text-xs text-[var(--text-primary)]"
                    >
                      {detail.explanation_history.map((v, idx) => (
                        <option key={v.id} value={v.id}>
                          {idx === 0
                            ? "Latest"
                            : `Historical v${detail.explanation_history.length - idx}`}{" "}
                          — {v.created_at.slice(0, 19).replace("T", " ")} (
                          {v.source === "DETERMINISTIC_FALLBACK"
                            ? "Deterministic"
                            : "AI Verified"}
                          )
                        </option>
                      ))}
                    </select>
                  </label>
                ) : null}

                <Button
                  onClick={() => void handleGenerate()}
                  disabled={generating || detail.is_excluded}
                >
                  {activeNote ? (
                    <RefreshCw className="w-4 h-4" aria-hidden="true" />
                  ) : (
                    <Sparkles className="w-4 h-4" aria-hidden="true" />
                  )}
                  <span>
                    {generating
                      ? "Generating..."
                      : activeNote
                        ? activeNote.is_stale
                          ? "Regenerate Stale Explanation"
                          : "Regenerate Explanation"
                        : "Generate Explanation"}
                  </span>
                </Button>
              </div>
            </div>

            {detail.is_excluded ? (
              <div className="rounded-xl border border-[#E6CE9E] bg-[var(--status-borderline-bg)] px-4 py-2.5 text-xs text-[var(--status-borderline-text)]">
                This report is currently excluded from longitudinal analysis. Include it from Lab Reports to generate a new explanation.
              </div>
            ) : null}

            {notice ? (
              <div
                role="status"
                className="rounded-xl border border-[#C5D8C9] bg-[var(--status-normal-bg)] px-4 py-2.5 text-xs text-[var(--status-normal-text)]"
              >
                {notice}
              </div>
            ) : null}
          </Card>

          <AgentStepper active={generating} />

          {/* Overall Summary Counts */}
          <div className="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-5 gap-3">
            <MetricCard
              label="Verified Tests"
              value={
                detail.high_findings.length +
                detail.low_findings.length +
                detail.normal_findings.length +
                detail.other_findings.length
              }
            />
            <MetricCard label="HIGH" value={detail.high_findings.length} />
            <MetricCard label="LOW" value={detail.low_findings.length} />
            <MetricCard label="NORMAL" value={detail.normal_findings.length} />
            <MetricCard label="UNKNOWN" value={detail.other_findings.length} />
          </div>

          {!activeNote ? (
            <EmptyState
              title="No report-level explanation generated yet"
              description={`Click "Generate Explanation" above to analyze ${detail.report_label} (${detail.report_date}).`}
            />
          ) : (
            <div className="space-y-6">
              {/* Source & Version Banner */}
              <Card padding="sm" className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex flex-wrap items-center gap-2">
                  <span
                    className={`px-2.5 py-1 rounded-full text-xs font-semibold border ${
                      activeNote.source === "DETERMINISTIC_FALLBACK"
                        ? "bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)] border-[#E6CE9E]"
                        : "bg-[var(--accent-surface)] text-[var(--accent-text)] border-[#CFD9CA]"
                    }`}
                  >
                    {activeNote.source === "DETERMINISTIC_FALLBACK"
                      ? "Deterministic Reference Summary"
                      : "Verified AI Explanation"}
                  </span>
                  <span className="px-2.5 py-1 rounded-full text-xs font-medium bg-[var(--bg-alt)] text-[var(--text-primary)] border border-[var(--border-subtle)]">
                    {isHistoricalView ? "Historical Version" : "Latest Version"}
                  </span>
                  {activeNote.is_stale ? (
                    <span className="px-2.5 py-1 rounded-full text-xs font-semibold bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)] border border-[#E6CE9E]">
                      Stale — Source data changed
                    </span>
                  ) : null}
                </div>
                <span className="text-xs text-[var(--text-secondary)]">
                  {activeNote.source === "DETERMINISTIC_FALLBACK"
                    ? "Verified Facts & Reference Guide"
                    : `Validation: ${activeNote.validation_status}`}{" "}
                  · Generated {activeNote.created_at.slice(0, 19).replace("T", " ")}
                </span>
              </Card>

              {/* Overall Summary */}
              {parsed?.overallSummary ? (
                <ExplanationSection title="Overall Summary">
                  <p className="m-0 text-[var(--text-primary)]">
                    {parsed.overallSummary}
                  </p>
                </ExplanationSection>
              ) : null}

              {/* Abnormal Findings Cards */}
              <div className="space-y-4">
                <h2 className="text-xl font-display font-medium m-0">
                  Abnormal Findings ({abnormalFindings.length})
                </h2>
                {abnormalFindings.length === 0 ? (
                  <Card padding="md">
                    <p className="text-sm text-[var(--text-secondary)] m-0">
                      No HIGH or LOW laboratory results were observed in this report.
                    </p>
                  </Card>
                ) : parsed && parsed.abnormalBlocks.length > 0 ? (
                  parsed.abnormalBlocks.map((block, idx) => {
                    const matched = abnormalFindings.find(
                      (f) =>
                        f.test_name.toLowerCase() === block.testName.toLowerCase()
                    ) ?? abnormalFindings[idx];
                    const relatedNote = parsed.importantObservations.find((obs) =>
                      obs.toLowerCase().includes("related tests in this report")
                    );
                    return (
                      <AbnormalFindingCard
                        key={`${block.testName}-${idx}`}
                        block={block}
                        finding={matched}
                        relatedNote={relatedNote}
                      />
                    );
                  })
                ) : (
                  abnormalFindings.map((f, idx) => (
                    <Card key={`${f.test_id || f.test_name}-${idx}`} padding="md">
                      <div className="flex items-center justify-between gap-2">
                        <div>
                          <div className="font-semibold text-[var(--text-primary)]">
                            {f.test_name}
                          </div>
                          <div className="text-xs text-[var(--text-secondary)] tabular-nums">
                            {f.value_text} {f.unit} (Reference: {f.ref_original_text || "Not provided"})
                          </div>
                        </div>
                        <StatusChip status={f.status} />
                      </div>
                    </Card>
                  ))
                )}
              </div>

              {/* Compact Normal Findings */}
              <ExplanationSection title={`Normal Findings (${detail.normal_findings.length})`}>
                <p className="m-0">
                  {parsed?.normalSummary ||
                    (detail.normal_findings.length > 0
                      ? `${detail.normal_findings.length} measurement(s) were within their printed reference ranges: ${detail.normal_findings.map((f) => f.test_name).join(", ")}.`
                      : "No NORMAL results were recorded in this report.")}
                </p>
              </ExplanationSection>

              {/* UNKNOWN Findings (kept strictly separate) */}
              {detail.other_findings.length > 0 ? (
                <ExplanationSection title={`Unknown / Missing Reference (${detail.other_findings.length})`}>
                  <ul className="list-disc pl-5 m-0 space-y-1">
                    {detail.other_findings.map((f, i) => (
                      <li key={i}>
                        <strong className="text-[var(--text-primary)]">{f.test_name}</strong>:{" "}
                        <span className="tabular-nums">{f.value_text} {f.unit}</span> — status is{" "}
                        <StatusChip status="UNKNOWN" /> (not assumed normal).
                      </li>
                    ))}
                  </ul>
                </ExplanationSection>
              ) : null}

              {/* Historical Comparison */}
              {parsed && parsed.historicalLines.length > 0 ? (
                <ExplanationSection title="Historical Comparison">
                  <ul className="list-disc pl-5 m-0 space-y-1">
                    {parsed.historicalLines.map((line, i) => (
                      <li key={i}>{line}</li>
                    ))}
                  </ul>
                </ExplanationSection>
              ) : null}

              {/* Doctor Discussion Points */}
              {parsed && parsed.discussionPoints.length > 0 ? (
                <ExplanationSection title="Suggested Doctor-Discussion Points">
                  <ul className="list-disc pl-5 m-0 space-y-1 text-[var(--text-primary)]">
                    {parsed.discussionPoints.map((pt, i) => (
                      <li key={i}>{pt}</li>
                    ))}
                  </ul>
                </ExplanationSection>
              ) : null}

              {/* Patient-facing Limitations (never raw technical validator warnings) */}
              {(activeNote.patient_limitations.length > 0 ||
                (parsed?.importantObservations.length ?? 0) > 0) ? (
                <div
                  role="note"
                  className="rounded-xl border border-[#E6CE9E] bg-[var(--status-borderline-bg)]/50 px-4 py-3 text-xs text-[var(--status-borderline-text)] space-y-1"
                >
                  <div className="font-semibold">Patient Notes &amp; Limitations</div>
                  <ul className="list-disc pl-5 m-0 space-y-0.5">
                    {activeNote.patient_limitations.map((lim, i) => (
                      <li key={`pl-${i}`}>{lim}</li>
                    ))}
                    {parsed?.importantObservations
                      .filter(
                        (obs) =>
                          !obs.toLowerCase().includes("related tests in this report") &&
                          !activeNote.patient_limitations.includes(obs)
                      )
                      .map((obs, i) => (
                        <li key={`obs-${i}`}>{obs}</li>
                      ))}
                  </ul>
                </div>
              ) : null}

              <MedicalDisclaimer text={activeNote.disclaimer} />
            </div>
          )}
        </div>
      ) : null}
    </div>
  );
}
