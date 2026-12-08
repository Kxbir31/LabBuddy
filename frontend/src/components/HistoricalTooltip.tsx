import type { DashboardTrendObservation } from "../types/api";
import { StatusChip } from "./StatusChip";

interface TooltipPayloadEntry {
  payload?: DashboardTrendObservation & { displayLabel?: string };
}

interface HistoricalTooltipProps {
  active?: boolean;
  payload?: TooltipPayloadEntry[];
  markerName: string;
}

export function HistoricalTooltip({
  active,
  payload,
  markerName,
}: HistoricalTooltipProps) {
  if (!active || !payload || payload.length === 0 || !payload[0].payload) {
    return null;
  }

  const obs = payload[0].payload;
  return (
    <div
      role="status"
      className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3.5 py-2.5 shadow-md text-xs space-y-1.5 max-w-[240px]"
    >
      <div className="flex items-center justify-between gap-3">
        <span className="font-semibold text-[var(--text-primary)] truncate">
          {markerName}
        </span>
        <StatusChip status={obs.status} />
      </div>
      <div className="text-sm font-semibold tabular-nums text-[var(--text-primary)]">
        {obs.value} {obs.unit}
      </div>
      <div className="text-[var(--text-secondary)] space-y-0.5">
        <div>Date: {obs.report_date}</div>
        <div>
          Reference: {obs.ref_original_text || "Not provided"}
        </div>
        <div>
          Source: {obs.file_name || `Report #${obs.report_id}`}
        </div>
      </div>
    </div>
  );
}
