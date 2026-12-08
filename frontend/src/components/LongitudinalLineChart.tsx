import {
  CartesianGrid,
  Line,
  LineChart,
  ReferenceArea,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import type { DashboardTrendObservation } from "../types/api";
import { HistoricalTooltip } from "./HistoricalTooltip";
import { getObservationColor } from "./StatusIndicator";

interface LongitudinalLineChartProps {
  markerName: string;
  unit: string;
  observations: DashboardTrendObservation[];
  refLow: number | null;
  refHigh: number | null;
  referenceRangeConsistent: boolean;
}

function formatShortDate(isoDate: string): string {
  const parts = isoDate.split("-");
  if (parts.length !== 3) return isoDate;
  const months = [
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
  ];
  const monthIdx = Number(parts[1]) - 1;
  const day = Number(parts[2]);
  return `${day} ${months[monthIdx] || parts[1]}`;
}

interface CustomDotProps {
  cx?: number;
  cy?: number;
  payload?: DashboardTrendObservation;
}

function ObservationDot({ cx, cy, payload }: CustomDotProps) {
  if (cx === undefined || cy === undefined || !payload) return null;
  const fill = getObservationColor(payload.status);
  return (
    <circle
      cx={cx}
      cy={cy}
      r={5}
      fill={fill}
      stroke="#FFFDF9"
      strokeWidth={2}
      data-status={payload.status}
    />
  );
}

export function LongitudinalLineChart({
  markerName,
  unit,
  observations,
  refLow,
  refHigh,
  referenceRangeConsistent,
}: LongitudinalLineChartProps) {
  const data = observations.map((obs, idx) => ({
    ...obs,
    xKey: `${obs.report_date}__${obs.report_id}__${idx}`,
  }));

  const vals = data.map((d) => d.value_canonical);
  const rawMin = Math.min(
    ...vals,
    referenceRangeConsistent && refLow !== null ? refLow : Infinity
  );
  const rawMax = Math.max(
    ...vals,
    referenceRangeConsistent && refHigh !== null ? refHigh : -Infinity
  );
  const span = rawMax - rawMin;
  const pad = Math.max(span * 0.2, Math.abs(rawMax || 1) * 0.08, 0.5);
  const yMin = Number((rawMin - pad).toFixed(2));
  const yMax = Number((rawMax + pad).toFixed(2));

  const labelByKey = new Map<string, string>();
  data.forEach((d) => {
    labelByKey.set(d.xKey, formatShortDate(d.report_date));
  });

  return (
    <div className="space-y-2">
      <div
        className="w-full h-48 sm:h-52"
        role="img"
        aria-label={`${markerName} longitudinal chart across ${observations.length} observation(s) in ${unit}`}
      >
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={data} margin={{ top: 10, right: 14, left: -12, bottom: 4 }}>
            <CartesianGrid stroke="#E6DFD3" strokeDasharray="3 3" vertical={false} />
            <XAxis
              dataKey="xKey"
              tickFormatter={(val: string) => labelByKey.get(val) ?? val}
              tick={{ fill: "#6B645B", fontSize: 11 }}
              stroke="#E6DFD3"
              interval={data.length > 6 ? "preserveStartEnd" : 0}
            />
            <YAxis
              domain={[yMin, yMax]}
              tick={{ fill: "#6B645B", fontSize: 11 }}
              stroke="#E6DFD3"
              width={48}
            />
            {referenceRangeConsistent && refLow !== null && refHigh !== null ? (
              <ReferenceArea
                y1={refLow}
                y2={refHigh}
                fill="#7E9C84"
                fillOpacity={0.14}
              />
            ) : null}
            <Tooltip
              content={<HistoricalTooltip markerName={markerName} />}
              cursor={{ stroke: "#C9A27A", strokeDasharray: "3 3" }}
            />
            <Line
              type="linear"
              dataKey="value_canonical"
              stroke="#75866D"
              strokeWidth={2.25}
              dot={<ObservationDot />}
              activeDot={{ r: 6.5, stroke: "#2B2824", strokeWidth: 1.5 }}
              isAnimationActive={false}
            />
          </LineChart>
        </ResponsiveContainer>
      </div>

      <div className="flex flex-wrap items-center gap-3 text-[11px] text-[var(--text-secondary)]">
        <span className="inline-flex items-center gap-1">
          <span className="w-2 h-2 rounded-full bg-[#7E9C84] inline-block" aria-hidden="true" />
          NORMAL
        </span>
        <span className="inline-flex items-center gap-1">
          <span className="w-2 h-2 rounded-full bg-[#C47B6B] inline-block" aria-hidden="true" />
          HIGH
        </span>
        <span className="inline-flex items-center gap-1">
          <span className="w-2 h-2 rounded-full bg-[#D2A55F] inline-block" aria-hidden="true" />
          LOW
        </span>
        {referenceRangeConsistent && refLow !== null && refHigh !== null ? (
          <span className="ml-auto tabular-nums">
            Ref: {refLow}–{refHigh} {unit}
          </span>
        ) : (
          <span className="ml-auto">Per-point ranges in tooltip</span>
        )}
      </div>
    </div>
  );
}
