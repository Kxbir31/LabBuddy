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
import type { ResultStatus, TestMeasurementPoint } from "../types/api";
import { getObservationColor } from "./StatusIndicator";

interface TrendChartProps {
  testName: string;
  unit: string | null;
  points: TestMeasurementPoint[];
  unitMismatch: boolean;
}

interface ChartPoint {
  xKey: string;
  date: string;
  value: number;
  unit: string;
  status: ResultStatus;
  ref: string;
  reportId: number;
}

function PointDot({
  cx,
  cy,
  payload,
}: {
  cx?: number;
  cy?: number;
  payload?: ChartPoint;
}) {
  if (cx === undefined || cy === undefined || !payload) return null;
  return (
    <circle
      cx={cx}
      cy={cy}
      r={5}
      fill={getObservationColor(payload.status)}
      stroke="#FFFDF9"
      strokeWidth={2}
    />
  );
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

  const chartData: ChartPoint[] = numericPoints.map((p, idx) => ({
    xKey: `${p.report_date}__${p.report_id}__${idx}`,
    date: p.report_date,
    value: p.value_canonical as number,
    unit: p.unit_normalized || p.unit,
    status: p.status,
    ref: p.ref_original_text || "Not provided",
    reportId: p.report_id,
  }));

  const dateByKey = new Map(chartData.map((d) => [d.xKey, d.date]));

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
  const pad = Math.max((maxVal - minVal) * 0.15, 0.5);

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
              dataKey="xKey"
              tickFormatter={(val: string) => dateByKey.get(val) ?? val}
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
              labelFormatter={(val: string) => `Date: ${dateByKey.get(val) ?? val}`}
              formatter={(value: number, _name: string, props: { payload?: ChartPoint }) => [
                `${value} ${props.payload?.unit || unit || ""} (${props.payload?.status || ""}) · Ref: ${props.payload?.ref || "Not provided"}`.trim(),
                testName,
              ]}
            />
            <Line
              type="linear"
              dataKey="value"
              stroke="#75866D"
              strokeWidth={2.5}
              dot={<PointDot />}
              activeDot={{ r: 6, stroke: "#2B2824", strokeWidth: 1.5 }}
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
