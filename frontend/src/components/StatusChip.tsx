import { ArrowDown, ArrowUp, CheckCircle2, HelpCircle } from "lucide-react";
import type { ResultStatus } from "../types/api";

interface StatusChipProps {
  status: ResultStatus;
  label?: string;
}

const config: Record<
  ResultStatus,
  { bg: string; text: string; border: string; Icon: typeof CheckCircle2; defaultLabel: string }
> = {
  HIGH: {
    bg: "bg-[var(--status-abnormal-bg)]",
    text: "text-[var(--status-abnormal-text)]",
    border: "border-[#E3BFB7]",
    Icon: ArrowUp,
    defaultLabel: "HIGH",
  },
  LOW: {
    bg: "bg-[var(--status-abnormal-bg)]",
    text: "text-[var(--status-abnormal-text)]",
    border: "border-[#E3BFB7]",
    Icon: ArrowDown,
    defaultLabel: "LOW",
  },
  NORMAL: {
    bg: "bg-[var(--status-normal-bg)]",
    text: "text-[var(--status-normal-text)]",
    border: "border-[#C5D8C9]",
    Icon: CheckCircle2,
    defaultLabel: "NORMAL",
  },
  UNKNOWN: {
    bg: "bg-[var(--status-borderline-bg)]",
    text: "text-[var(--status-borderline-text)]",
    border: "border-[#E6CE9E]",
    Icon: HelpCircle,
    defaultLabel: "UNKNOWN",
  },
};

export function StatusChip({ status, label }: StatusChipProps) {
  const item = config[status] ?? config.UNKNOWN;
  const Icon = item.Icon;
  return (
    <span
      className={`inline-flex items-center gap-1 px-2.5 py-0.5 rounded-full text-xs font-semibold border ${item.bg} ${item.text} ${item.border}`}
    >
      <Icon className="w-3 h-3 shrink-0" aria-hidden="true" />
      <span>{label ?? item.defaultLabel}</span>
    </span>
  );
}
