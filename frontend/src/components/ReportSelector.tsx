import type { ReportExplanationListItem } from "../types/api";

interface ReportSelectorProps {
  reports: ReportExplanationListItem[];
  selectedReportId: number | null;
  onChange: (reportId: number) => void;
  label?: string;
}

export function ReportSelector({
  reports,
  selectedReportId,
  onChange,
  label = "Select Laboratory Report",
}: ReportSelectorProps) {
  return (
    <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
      <span>{label}</span>
      <select
        value={selectedReportId ?? ""}
        onChange={(e) => onChange(Number(e.target.value))}
        className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3.5 py-2 text-sm text-[var(--text-primary)] focus:border-[var(--accent-hover)]"
      >
        {reports.map((r) => (
          <option key={r.report_id} value={r.report_id}>
            {r.report_label} — {r.report_date} ({r.verified_test_count} tests
            {r.abnormal_count > 0 ? `, ${r.abnormal_count} abnormal` : ""})
          </option>
        ))}
      </select>
    </label>
  );
}
