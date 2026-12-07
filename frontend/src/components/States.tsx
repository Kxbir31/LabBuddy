import React from "react";
import { AlertCircle, Info, Loader2, ShieldAlert } from "lucide-react";
import { Card } from "./Card";

export function LoadingState({ message = "Loading laboratory data..." }: { message?: string }) {
  return (
    <Card className="flex items-center gap-3 text-sm text-[var(--text-secondary)]" padding="md">
      <Loader2 className="w-4 h-4 animate-spin text-[var(--accent-hover)]" aria-hidden="true" />
      <span>{message}</span>
    </Card>
  );
}

export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description: string;
  action?: React.ReactNode;
}) {
  return (
    <Card className="text-center py-8 px-6" padding="lg">
      <Info className="w-6 h-6 mx-auto mb-2 text-[var(--accent-text)]" aria-hidden="true" />
      <h3 className="text-lg font-display mb-1">{title}</h3>
      <p className="text-sm text-[var(--text-secondary)] max-w-md mx-auto">{description}</p>
      {action ? <div className="mt-4">{action}</div> : null}
    </Card>
  );
}

export function ErrorState({
  message,
  onRetry,
}: {
  message: string;
  onRetry?: () => void;
}) {
  return (
    <div
      role="alert"
      className="rounded-xl border border-[#E3BFB7] bg-[var(--status-abnormal-bg)] px-4 py-3 text-sm text-[var(--status-abnormal-text)] flex items-start justify-between gap-3"
    >
      <div className="flex items-start gap-2.5">
        <AlertCircle className="w-4 h-4 mt-0.5 shrink-0" aria-hidden="true" />
        <span>{message}</span>
      </div>
      {onRetry ? (
        <button
          type="button"
          onClick={onRetry}
          className="text-xs font-semibold underline shrink-0 cursor-pointer"
        >
          Retry
        </button>
      ) : null}
    </div>
  );
}

export function MedicalDisclaimer({ text }: { text?: string }) {
  return (
    <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-alt)] px-4 py-3 text-xs text-[var(--text-secondary)] flex items-start gap-2.5">
      <ShieldAlert className="w-4 h-4 mt-0.5 shrink-0 text-[var(--accent-text)]" aria-hidden="true" />
      <p className="m-0 leading-relaxed">
        {text ||
          "Informational and educational tool only. LabBuddy does not provide medical diagnoses, prescribe treatments, or replace consultation with a qualified healthcare professional."}
      </p>
    </div>
  );
}
