import React from "react";
import { Card } from "./Card";

interface MetricCardProps {
  label: string;
  value: string | number;
  hint?: string;
  icon?: React.ReactNode;
}

export function MetricCard({ label, value, hint, icon }: MetricCardProps) {
  return (
    <Card interactive padding="sm" className="flex flex-col justify-between gap-2">
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs font-medium uppercase tracking-wider text-[var(--text-secondary)]">
          {label}
        </span>
        {icon ? <span className="text-[var(--accent-text)]">{icon}</span> : null}
      </div>
      <div className="text-2xl font-display font-medium text-[var(--text-primary)] tabular-nums">
        {value}
      </div>
      {hint ? <div className="text-xs text-[var(--text-secondary)]">{hint}</div> : null}
    </Card>
  );
}
