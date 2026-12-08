import type { ResultStatus } from "../types/api";
import { StatusChip } from "./StatusChip";

export function getObservationColor(status: ResultStatus): string {
  switch (status) {
    case "HIGH":
      return "#C47B6B";
    case "LOW":
      return "#D2A55F";
    case "NORMAL":
      return "#7E9C84";
    default:
      return "#6B645B";
  }
}

export function StatusIndicator({
  status,
  label,
}: {
  status: ResultStatus;
  label?: string;
}) {
  return <StatusChip status={status} label={label} />;
}
