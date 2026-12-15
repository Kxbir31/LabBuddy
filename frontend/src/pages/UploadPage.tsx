import { useState } from "react";
import { AlertTriangle, CheckCircle2, ClipboardCheck, ShieldCheck } from "lucide-react";
import { uploadWithProgress } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { PageHeader } from "../components/PageHeader";
import { ErrorState, MedicalDisclaimer } from "../components/States";
import { UploadZone } from "../components/UploadZone";
import type { ReportUploadData } from "../types/api";

interface UploadPageProps {
  onUploaded: (reportId: number, route: NavRoute) => void;
}

export function UploadPage({ onUploaded }: UploadPageProps) {
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<ReportUploadData | null>(null);

  async function handleUpload(file: File, reportDate: string) {
    if (uploading) return;
    setUploading(true);
    setProgress(0);
    setError(null);
    setResult(null);

    const formData = new FormData();
    formData.append("file", file);
    if (reportDate) {
      formData.append("report_date", reportDate);
    }

    try {
      const data = await uploadWithProgress<ReportUploadData>(
        "/api/v1/reports/upload",
        formData,
        (pct) => setProgress(pct)
      );
      setResult(data);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Upload failed.");
    } finally {
      setUploading(false);
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="Upload Laboratory Report"
        subtitle="Upload a digital laboratory PDF to extract verified test values and prepare your report-level explanation."
      />

      <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
        {[
          {
            step: "1. Upload",
            text: "Select a digital PDF up to 20 MB with an optional report date override.",
          },
          {
            step: "2. Analyse",
            text: "LabBuddy parses verified tests, units, and printed reference intervals.",
          },
          {
            step: "3. Understand",
            text: "Generate a grounded report-level explanation and track longitudinal trends.",
          },
        ].map((item) => (
          <Card key={item.step} padding="sm" className="bg-[var(--bg-alt)]/50">
            <div className="text-xs font-semibold uppercase tracking-wider text-[var(--accent-text)] mb-1">
              {item.step}
            </div>
            <p className="text-xs text-[var(--text-secondary)] m-0 leading-relaxed">
              {item.text}
            </p>
          </Card>
        ))}
      </div>

      <Card padding="lg" className="space-y-5">
        <UploadZone
          uploading={uploading}
          uploadProgress={progress}
          onSubmit={(file, date) => void handleUpload(file, date)}
        />

        {error ? <ErrorState message={error} /> : null}

        {result ? (() => {
          const verifiedCount = result.report.verified_count ?? 0;
          const needsReviewCount = result.report.needs_review_count ?? 0;
          const unparsedCount =
            result.unparsed_row_count ?? result.report.unparsed_row_count ?? 0;
          const requiresReview =
            result.processing_status === "needs_review" ||
            needsReviewCount > 0 ||
            unparsedCount > 0;
          return (
            <div
              role="status"
              className={`rounded-xl border p-4 text-sm space-y-3 ${
                requiresReview
                  ? "border-[#E6CE9E] bg-[var(--status-borderline-bg)] text-[var(--status-borderline-text)]"
                  : "border-[#C5D8C9] bg-[var(--status-normal-bg)] text-[var(--status-normal-text)]"
              }`}
            >
              <div className="flex items-start gap-2.5">
                {requiresReview ? (
                  <AlertTriangle className="w-5 h-5 mt-0.5 shrink-0" aria-hidden="true" />
                ) : (
                  <CheckCircle2 className="w-5 h-5 mt-0.5 shrink-0" aria-hidden="true" />
                )}
                <div>
                  <div className="font-semibold">
                    {requiresReview ? "Needs Review" : "Processed"}: {result.report.file_name}
                  </div>
                  <div className="text-xs mt-0.5 tabular-nums">
                    Report date: {result.report.report_date} ·{" "}
                    <span>{result.extracted_count} extracted</span> (
                    <span>{verifiedCount} verified</span> ·{" "}
                    <span>{needsReviewCount} needs review</span>)
                    {unparsedCount > 0 ? ` · ${unparsedCount} unparsed row(s)` : ""}
                  </div>
                </div>
              </div>
              <div className="flex flex-wrap gap-2">
                {requiresReview ? (
                  <Button
                    size="sm"
                    onClick={() => onUploaded(result.report.id, "review")}
                  >
                    <ClipboardCheck className="w-4 h-4 mr-1.5" aria-hidden="true" />
                    Review Unresolved Items
                  </Button>
                ) : null}
                <Button
                  size="sm"
                  variant={requiresReview ? "secondary" : "primary"}
                  onClick={() => onUploaded(result.report.id, "reports")}
                >
                  Open Report Results
                </Button>
                <Button
                  size="sm"
                  variant="secondary"
                  onClick={() => onUploaded(result.report.id, "explanations")}
                >
                  Generate AI Explanation
                </Button>
              </div>
            </div>
          );
        })() : null}
      </Card>

      <div className="flex items-start gap-2 text-xs text-[var(--text-secondary)]">
        <ShieldCheck className="w-4 h-4 mt-0.5 text-[var(--accent-text)] shrink-0" aria-hidden="true" />
        <span>
          Files are processed privately under your authenticated session and can be excluded or deleted at any time from Lab Reports or Settings.
        </span>
      </div>

      <MedicalDisclaimer />
    </div>
  );
}
