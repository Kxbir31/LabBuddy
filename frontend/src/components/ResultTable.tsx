import { useState } from "react";
import { ChevronDown } from "lucide-react";
import type { LabResultViewerItem } from "../types/api";
import { StatusChip } from "./StatusChip";

interface ResultTableProps {
  results: LabResultViewerItem[];
  sortAbnormalFirst?: boolean;
}

const statusWeight: Record<string, number> = {
  HIGH: 0,
  LOW: 1,
  UNKNOWN: 2,
  NORMAL: 3,
};

function ResultRow({ item }: { item: LabResultViewerItem }) {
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
            <span>{item.display_name}</span>
            {item.parse_status === "NEEDS_REVIEW" ? (
              <span className="inline-block px-2 py-0.5 rounded-full text-[11px] font-medium border bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)] border-[#E6CE9E]">
                Needs Review
              </span>
            ) : null}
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
              <span>
                <strong className="text-[var(--text-primary)]">Original Label:</strong>{" "}
                {item.original_name}
              </span>
              {item.has_history ? (
                <span>
                  <strong className="text-[var(--text-primary)]">Observations:</strong>{" "}
                  <span className="tabular-nums">{item.history_count}</span>
                </span>
              ) : null}
              {item.derived_watch_state ? (
                <span>
                  <strong className="text-[var(--text-primary)]">Watch State:</strong>{" "}
                  {item.derived_watch_state.replace(/_/g, " ")}
                </span>
              ) : null}
              {item.is_lab_critical ? (
                <span className="font-semibold text-[var(--status-abnormal-text)]">
                  Lab-flagged critical value
                </span>
              ) : null}
            </div>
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
            <ResultRow key={`${item.id}-${idx}`} item={item} />
          ))}
        </tbody>
      </table>
    </div>
  );
}
