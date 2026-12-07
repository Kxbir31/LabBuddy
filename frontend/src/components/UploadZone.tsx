import React, { useRef, useState } from "react";
import { FileText, UploadCloud } from "lucide-react";
import { Button } from "./Button";

const MAX_PDF_SIZE_MB = 20;
const MAX_PDF_SIZE_BYTES = MAX_PDF_SIZE_MB * 1024 * 1024;

interface UploadZoneProps {
  uploading: boolean;
  uploadProgress: number | null;
  onSubmit: (file: File, reportDate: string) => void;
}

export function UploadZone({ uploading, uploadProgress, onSubmit }: UploadZoneProps) {
  const inputRef = useRef<HTMLInputElement | null>(null);
  const [selectedFile, setSelectedFile] = useState<File | null>(null);
  const [reportDate, setReportDate] = useState("");
  const [consentChecked, setConsentChecked] = useState(false);
  const [dragActive, setDragActive] = useState(false);
  const [validationError, setValidationError] = useState<string | null>(null);

  function validateAndSelect(file: File | null) {
    setValidationError(null);
    if (!file) return;
    const isPdf =
      file.type === "application/pdf" || file.name.toLowerCase().endsWith(".pdf");
    if (!isPdf) {
      setSelectedFile(null);
      setValidationError("Only digital PDF files (.pdf) are supported.");
      return;
    }
    if (file.size > MAX_PDF_SIZE_BYTES) {
      setSelectedFile(null);
      setValidationError(
        `File exceeds the ${MAX_PDF_SIZE_MB} MB backend upload limit.`
      );
      return;
    }
    setSelectedFile(file);
  }

  function handleFormSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (uploading) return;
    if (!selectedFile) {
      setValidationError("Please choose a digital laboratory PDF file first.");
      return;
    }
    if (!consentChecked) {
      setValidationError("Please confirm consent before uploading your report.");
      return;
    }
    setValidationError(null);
    onSubmit(selectedFile, reportDate);
  }

  return (
    <form onSubmit={handleFormSubmit} className="space-y-5">
      <div
        onDragOver={(e) => {
          e.preventDefault();
          setDragActive(true);
        }}
        onDragLeave={() => setDragActive(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragActive(false);
          const dropped = e.dataTransfer.files?.[0] ?? null;
          validateAndSelect(dropped);
        }}
        onClick={() => inputRef.current?.click()}
        onKeyDown={(e) => {
          if (e.key === "Enter" || e.key === " ") {
            e.preventDefault();
            inputRef.current?.click();
          }
        }}
        tabIndex={0}
        role="button"
        aria-label="Drop a laboratory PDF here or press Enter to select a file"
        className={`rounded-2xl border-2 border-dashed p-8 text-center transition-colors duration-150 cursor-pointer ${
          dragActive
            ? "border-[var(--accent-hover)] bg-[var(--accent-surface)]/70"
            : "border-[var(--border-subtle)] bg-[var(--bg-alt)]/50 hover:border-[var(--accent-primary)]"
        }`}
      >
        <input
          ref={inputRef}
          type="file"
          accept=".pdf,application/pdf"
          className="hidden"
          onChange={(e) => validateAndSelect(e.target.files?.[0] ?? null)}
        />
        <UploadCloud
          className="w-9 h-9 mx-auto mb-3 text-[var(--accent-text)]"
          strokeWidth={1.6}
          aria-hidden="true"
        />
        {selectedFile ? (
          <div className="space-y-1">
            <div className="inline-flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
              <FileText className="w-4 h-4 text-[var(--accent-text)]" aria-hidden="true" />
              <span>{selectedFile.name}</span>
            </div>
            <p className="text-xs text-[var(--text-secondary)] m-0">
              {(selectedFile.size / 1024 / 1024).toFixed(2)} MB — Click or drop another PDF to replace
            </p>
          </div>
        ) : (
          <div className="space-y-1">
            <p className="text-sm font-medium text-[var(--text-primary)] m-0">
              Drag and drop your digital laboratory PDF here, or click to browse
            </p>
            <p className="text-xs text-[var(--text-secondary)] m-0">
              Digital PDFs only, up to {MAX_PDF_SIZE_MB} MB. Scanned image-only PDFs are rejected.
            </p>
          </div>
        )}
      </div>

      <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
        <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
          <span>Report Date (optional override)</span>
          <input
            type="date"
            value={reportDate}
            onChange={(e) => setReportDate(e.target.value)}
            className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-card)] px-3.5 py-2 text-sm text-[var(--text-primary)]"
          />
        </label>
        <div className="rounded-xl bg-[var(--bg-alt)]/70 border border-[var(--border-subtle)] px-4 py-3 text-xs text-[var(--text-secondary)]">
          <strong className="text-[var(--text-primary)] block mb-0.5">
            What is stored &amp; why
          </strong>
          Extracted test values, units, reference ranges, and report dates are stored privately under your account so LabBuddy can track changes over time and generate grounded explanations.
        </div>
      </div>

      <label className="flex items-start gap-2.5 text-xs text-[var(--text-primary)] cursor-pointer">
        <input
          type="checkbox"
          checked={consentChecked}
          onChange={(e) => setConsentChecked(e.target.checked)}
          className="mt-0.5 rounded border-[var(--border-subtle)]"
        />
        <span>
          I understand that LabBuddy stores my uploaded laboratory report privately under my account for longitudinal tracking and educational analysis, not medical diagnosis.
        </span>
      </label>

      {validationError ? (
        <div
          role="alert"
          className="rounded-xl border border-[#E3BFB7] bg-[var(--status-abnormal-bg)] px-4 py-2.5 text-xs text-[var(--status-abnormal-text)]"
        >
          {validationError}
        </div>
      ) : null}

      {uploading && uploadProgress !== null ? (
        <div className="space-y-1" aria-label="Upload progress">
          <div className="flex justify-between text-xs text-[var(--text-secondary)]">
            <span>Uploading PDF...</span>
            <span className="tabular-nums">{uploadProgress}%</span>
          </div>
          <div className="h-1.5 w-full rounded-full bg-[var(--bg-alt)] overflow-hidden">
            <div
              className="h-full bg-[var(--accent-primary)] transition-all duration-150"
              style={{ width: `${uploadProgress}%` }}
            />
          </div>
        </div>
      ) : null}

      <div>
        <Button type="submit" disabled={uploading} size="lg">
          {uploading ? "Uploading & Processing..." : "Upload & Process Report"}
        </Button>
      </div>
    </form>
  );
}
