import { ArrowUpRight } from "lucide-react";
import type { TrendSummaryItem } from "../types/api";
import { Card } from "./Card";
import { LongitudinalLineChart } from "./LongitudinalLineChart";
import { StatusIndicator } from "./StatusIndicator";
import { TrendSummary } from "./TrendSummary";

interface TrendChartCardProps {
  item: TrendSummaryItem;
  onViewHistory: (testId: string) => void;
}

export function TrendChartCard({ item, onViewHistory }: TrendChartCardProps) {
  return (
    <Card interactive padding="md" className="flex flex-col justify-between gap-4">
      {/* Top Section */}
      <div className="space-y-2">
        <div className="flex items-start justify-between gap-2">
          <h3 className="text-base font-semibold m-0 text-[var(--text-primary)] leading-snug">
            {item.test_name}
          </h3>
          <StatusIndicator status={item.current_status} />
        </div>

        <div className="flex items-baseline justify-between gap-2">
          <div className="tabular-nums">
            <span className="text-2xl font-semibold text-[var(--text-primary)]">
              {item.latest_value_text || item.latest_value || "—"}
            </span>{" "}
            <span className="text-xs text-[var(--text-secondary)]">
              {item.unit}
            </span>
          </div>
          <span className="text-[11px] font-medium px-2 py-0.5 rounded-full bg-[var(--bg-alt)] text-[var(--text-secondary)] border border-[var(--border-subtle)] tabular-nums">
            {item.times_seen} {item.times_seen === 1 ? "Observation" : "Observations"}
          </span>
        </div>
      </div>

      {/* Main Chart Section */}
      {item.unit_mismatch ? (
        <div className="rounded-xl border border-[#E6CE9E] bg-[var(--status-borderline-bg)]/60 p-3.5 text-xs text-[var(--status-borderline-text)] space-y-2">
          <div className="font-semibold">
            Incompatible units recorded across reports
          </div>
          <p className="m-0">
            Observations with different measurement units are separated rather than connected on a single scale.
          </p>
          <ul className="list-disc pl-4 m-0 space-y-0.5 tabular-nums">
            {item.observations.map((obs, idx) => (
              <li key={`${obs.report_id}-${idx}`}>
                {obs.report_date}: {obs.value} {obs.unit} ({obs.status})
              </li>
            ))}
          </ul>
        </div>
      ) : (
        <LongitudinalLineChart
          markerName={item.test_name}
          unit={item.unit}
          observations={item.observations}
          refLow={item.ref_low}
          refHigh={item.ref_high}
          referenceRangeConsistent={item.reference_range_consistent}
        />
      )}

      {/* Bottom Summary & Action */}
      <div className="space-y-3">
        <TrendSummary item={item} />
        <button
          type="button"
          onClick={() => onViewHistory(item.test_id)}
          className="inline-flex items-center gap-1 text-xs font-semibold text-[var(--accent-text)] hover:underline cursor-pointer bg-transparent border-0 p-0"
        >
          <span>View Full History</span>
          <ArrowUpRight className="w-3.5 h-3.5" aria-hidden="true" />
        </button>
      </div>
    </Card>
  );
}
