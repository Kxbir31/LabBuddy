import { useState } from "react";
import { ChevronDown } from "lucide-react";
import type { ReportFindingItem } from "../types/api";
import { StatusChip } from "./StatusChip";

interface ResultTableProps {
  results: ReportFindingItem[];
  sortAbnormalFirst?: boolean;
}

const statusWeight: Record<string, number> = {
  HIGH: 0,
  LOW: 1,
  UNKNOWN: 2,
  NORMAL: 3,
};

function ResultRow({ item }: { item: ReportFindingItem }) {
  const [expanded, setExpanded] = useState(false);

  return (
    <>
      <tr
        onClick={() => setExpanded((v) => !v)}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            setExpanded((v) => !v);
          }
        }}
        tabIndex={0}
        role="button"
        aria-expanded={expanded}
        className="border-b border-[var(--border-subtle)] hover:bg-[var(--bg-alt)]/60 transition-colors cursor-pointer"
      >
        <td className="py-3 px-3 text-sm font-medium text-[var(--text-primary)]">
          <div className="flex items-center gap-2">
            <ChevronDown
              className={`w-4 h-4 text-[var(--text-secondary)] transition-transform duration-200 shrink-0 ${
                expanded ? "rotate-180" : ""
              }`}
              aria-hidden="true"
            />
            <span>{item.test_name}</span>
          </div>
        </td>
        <td className="py-3 px-3 text-sm text-right font-semibold tabular-nums text-[var(--text-primary)]">
          {item.value_text}
        </td>
        <td className="py-3 px-3 text-sm text-[var(--text-secondary)]">
          {item.unit || "—"}
        </td>
        <td className="py-3 px-3 text-sm text-[var(--text-secondary)] tabular-nums">
          {item.ref_original_text || "Not provided"}
        </td>
        <td className="py-3 px-3">
          <StatusChip status={item.status} />
        </td>
      </tr>
      {expanded ? (
        <tr className="bg-[var(--bg-alt)]/45 border-b border-[var(--border-subtle)]">
          <td colSpan={5} className="px-6 py-3 text-xs text-[var(--text-secondary)]">
            <div className="flex flex-wrap gap-x-6 gap-y-1">
              <span>
                <strong className="text-[var(--text-primary)]">Canonical ID:</strong>{" "}
                {item.test_id || "Unmapped"}
              </span>
              {item.previous_value != null && item.previous_date ? (
                <span>
                  <strong className="text-[var(--text-primary)]">Prior Observation:</strong>{" "}
                  <span className="tabular-nums">{item.previous_value}</span> {item.unit} on{" "}
                  {item.previous_date}
                </span>
              ) : null}
              {item.trend_label ? (
                <span>
                  <strong className="text-[var(--text-primary)]">Trend:</strong>{" "}
                  {item.trend_label.replace(/_/g, " ")}
                </span>
              ) : null}
              {item.is_lab_critical ? (
                <span className="font-semibold text-[var(--status-abnormal-text)]">
                  Lab-flagged critical value
                </span>
              ) : null}
            </div>
            {item.narrative ? (
              <p className="mt-2 mb-0 text-[var(--text-primary)] leading-relaxed">
                {item.narrative}
              </p>
            ) : null}
          </td>
        </tr>
      ) : null}
    </>
  );
}

export function ResultTable({ results, sortAbnormalFirst = true }: ResultTableProps) {
  const ordered = sortAbnormalFirst
    ? [...results].sort(
        (a, b) => (statusWeight[a.status] ?? 9) - (statusWeight[b.status] ?? 9)
      )
    : results;

  return (
    <div className="overflow-x-auto">
      <table className="w-full border-collapse text-left">
        <thead>
          <tr className="border-b border-[var(--border-subtle)] text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
            <th className="py-2.5 px-3">Test</th>
            <th className="py-2.5 px-3 text-right">Value</th>
            <th className="py-2.5 px-3">Unit</th>
            <th className="py-2.5 px-3">Reference Range</th>
            <th className="py-2.5 px-3">Status</th>
          </tr>
        </thead>
        <tbody>
          {ordered.map((item, idx) => (
            <ResultRow key={`${item.test_id || item.test_name}-${idx}`} item={item} />
          ))}
        </tbody>
      </table>
    </div>
  );
}
