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
import type { TestMeasurementPoint } from "../types/api";

interface TrendChartProps {
  testName: string;
  unit: string | null;
  points: TestMeasurementPoint[];
  unitMismatch: boolean;
}

export function TrendChart({
  testName,
  unit,
  points,
  unitMismatch,
}: TrendChartProps) {
  const numericPoints = points.filter((p) => p.value_canonical !== null);

  if (unitMismatch) {
    return (
      <div className="rounded-xl border border-[#E6CE9E] bg-[var(--status-borderline-bg)] p-4 text-sm text-[var(--status-borderline-text)]">
        Incompatible units were detected across reports for {testName}. Trend line
        plotting is disabled to avoid misleading comparisons.
      </div>
    );
  }

  if (numericPoints.length === 0) {
    return (
      <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-alt)] p-4 text-sm text-[var(--text-secondary)]">
        No numeric observations available to plot for {testName}.
      </div>
    );
  }

  const chartData = numericPoints.map((p) => ({
    date: p.report_date,
    value: p.value_canonical as number,
    unit: p.unit_normalized || p.unit,
    status: p.status,
    ref: p.ref_original_text || "Not provided",
  }));

  const firstRefLow = numericPoints[0].ref_low_canonical;
  const firstRefHigh = numericPoints[0].ref_high_canonical;
  const consistentRef =
    firstRefLow !== null &&
    firstRefHigh !== null &&
    numericPoints.every(
      (p) =>
        p.ref_low_canonical === firstRefLow && p.ref_high_canonical === firstRefHigh
    );

  const values = chartData.map((d) => d.value);
  const minVal = Math.min(
    ...values,
    consistentRef && firstRefLow !== null ? firstRefLow : Infinity
  );
  const maxVal = Math.max(
    ...values,
    consistentRef && firstRefHigh !== null ? firstRefHigh : -Infinity
  );
  const pad = Math.max((maxVal - minVal) * 0.15, 1);

  return (
    <div className="space-y-3">
      <div
        className="w-full h-64"
        role="img"
        aria-label={`Line chart of ${testName} values over time in ${unit || "recorded units"}`}
      >
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={chartData} margin={{ top: 12, right: 20, left: 4, bottom: 8 }}>
            <CartesianGrid stroke="#E6DFD3" strokeDasharray="3 3" />
            <XAxis
              dataKey="date"
              tick={{ fill: "#6B645B", fontSize: 12 }}
              stroke="#E6DFD3"
            />
            <YAxis
              domain={[Number((minVal - pad).toFixed(2)), Number((maxVal + pad).toFixed(2))]}
              tick={{ fill: "#6B645B", fontSize: 12 }}
              stroke="#E6DFD3"
            />
            {consistentRef && firstRefLow !== null && firstRefHigh !== null ? (
              <ReferenceArea
                y1={firstRefLow}
                y2={firstRefHigh}
                fill="#7E9C84"
                fillOpacity={0.14}
              />
            ) : null}
            <Tooltip
              contentStyle={{
                backgroundColor: "#FFFDF9",
                borderColor: "#E6DFD3",
                borderRadius: "12px",
                fontSize: "12px",
                color: "#2B2824",
              }}
              formatter={(value: number) => [`${value} ${unit || ""}`.trim(), testName]}
            />
            <Line
              type="monotone"
              dataKey="value"
              stroke="#75866D"
              strokeWidth={2.5}
              dot={{ r: 4.5, fill: "#8A9A82", stroke: "#FFFDF9", strokeWidth: 2 }}
              activeDot={{ r: 6, fill: "#45543E" }}
              isAnimationActive={false}
            />
          </LineChart>
        </ResponsiveContainer>
      </div>
      <p className="text-xs text-[var(--text-secondary)] m-0">
        Text summary: {numericPoints.length} verified observation(s) for {testName}
        {unit ? ` (${unit})` : ""} from {chartData[0].date} ({chartData[0].value}) to{" "}
        {chartData[chartData.length - 1].date} ({chartData[chartData.length - 1].value}).
        {consistentRef && firstRefLow !== null && firstRefHigh !== null
          ? ` Shaded band shows reference range ${firstRefLow}–${firstRefHigh}.`
          : ""}
      </p>
    </div>
  );
}
