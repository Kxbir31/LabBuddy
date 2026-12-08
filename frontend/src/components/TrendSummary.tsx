import type { TrendSummaryItem } from "../types/api";

export function formatObjectiveChange(item: TrendSummaryItem): string {
  if (item.unit_mismatch) {
    return "Units differ across reports; numeric change omitted.";
  }
  if (item.times_seen < 2 || item.previous_value === null) {
    return "More reports are needed to establish a trend.";
  }
  if (!item.comparable_change || item.absolute_change === null) {
    return "Previous measurement is not directly comparable.";
  }
  const sign = item.absolute_change > 0 ? "+" : "";
  const unitSuffix = item.unit ? ` ${item.unit}` : "";
  const pctPart =
    item.percent_change !== null
      ? ` (${item.percent_change > 0 ? "+" : ""}${item.percent_change}%)`
      : "";
  return `Changed by ${sign}${item.absolute_change}${unitSuffix}${pctPart} since previous observation.`;
}

export function TrendSummary({ item }: { item: TrendSummaryItem }) {
  const changeLine = formatObjectiveChange(item);

  return (
    <div className="space-y-1.5 text-xs text-[var(--text-secondary)] pt-3 border-t border-[var(--border-subtle)]">
      <div className="text-[var(--text-primary)] font-medium">{changeLine}</div>
      <div className="grid grid-cols-2 gap-x-3 gap-y-1 tabular-nums">
        <div>
          Previous:{" "}
          <span className="text-[var(--text-primary)] font-medium">
            {item.previous_value !== null
              ? `${item.previous_value} ${item.unit}`.trim()
              : "—"}
          </span>
        </div>
        <div>
          Last recorded:{" "}
          <span className="text-[var(--text-primary)] font-medium whitespace-nowrap">
            {item.latest_date ?? "—"}
          </span>
        </div>
        {item.times_seen >= 2 &&
        !item.unit_mismatch &&
        item.lowest_value !== null &&
        item.highest_value !== null ? (
          <div className="col-span-2">
            Observed range:{" "}
            <span className="text-[var(--text-primary)] font-medium">
              {item.lowest_value} – {item.highest_value} {item.unit}
            </span>
          </div>
        ) : null}
      </div>
    </div>
  );
}
