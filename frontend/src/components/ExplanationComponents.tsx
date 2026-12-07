import { AlertTriangle, CheckCircle2, HelpCircle, Stethoscope } from "lucide-react";
import type { ReportFindingItem, ResultStatus } from "../types/api";
import { Card } from "./Card";
import { StatusChip } from "./StatusChip";

export interface ParsedAbnormalBlock {
  header: string;
  testName: string;
  measuredLine: string;
  narrative: string;
  whatItMeasures?: string;
  whatResultMeans?: string;
  possibleExplanations: string[];
  precautions?: string;
  whenToSeekCare?: string;
  questions: string[];
}

export interface ParsedSummarySections {
  overallSummary: string;
  abnormalBlocks: ParsedAbnormalBlock[];
  normalSummary: string;
  historicalLines: string[];
  importantObservations: string[];
  discussionPoints: string[];
  conclusion: string;
}

export function parseReportSummarySections(summaryText: string): ParsedSummarySections {
  const lines = summaryText.split(/\r?\n/);
  let currentSection = "";
  const buckets: Record<string, string[]> = {
    A: [],
    B: [],
    C: [],
    D: [],
    E: [],
    F: [],
    G: [],
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (/^A\.\s+Overall Summary/i.test(trimmed)) {
      currentSection = "A";
      continue;
    }
    if (/^B\.\s+Abnormal Findings/i.test(trimmed)) {
      currentSection = "B";
      continue;
    }
    if (/^C\.\s+Normal Findings/i.test(trimmed)) {
      currentSection = "C";
      continue;
    }
    if (/^D\.\s+Historical Comparison/i.test(trimmed)) {
      currentSection = "D";
      continue;
    }
    if (/^E\.\s+Important Observations/i.test(trimmed)) {
      currentSection = "E";
      continue;
    }
    if (/^F\.\s+Suggested Doctor-Discussion Points/i.test(trimmed)) {
      currentSection = "F";
      continue;
    }
    if (/^G\.\s+Conclusion/i.test(trimmed)) {
      currentSection = "G";
      continue;
    }
    if (/^H\.\s+Medical Disclaimer/i.test(trimmed)) {
      currentSection = "H";
      continue;
    }
    if (currentSection && buckets[currentSection] && trimmed) {
      buckets[currentSection].push(line);
    }
  }

  const abnormalBlocks: ParsedAbnormalBlock[] = [];
  let activeBlock: ParsedAbnormalBlock | null = null;

  for (const rawLine of buckets.B) {
    const trimmed = rawLine.trim();
    if (rawLine.startsWith("- ") && (activeBlock === null || rawLine.includes("Reference:"))) {
      if (activeBlock) abnormalBlocks.push(activeBlock);
      const body = rawLine.slice(2).trim();
      const colonIdx = body.indexOf(":");
      const testName = colonIdx > 0 ? body.slice(0, colonIdx).trim() : "Abnormal Finding";
      const rest = colonIdx > 0 ? body.slice(colonIdx + 1).trim() : body;
      const dotIdx = rest.indexOf(". ");
      const measuredLine = dotIdx > 0 ? rest.slice(0, dotIdx + 1) : rest;
      const narrative = dotIdx > 0 ? rest.slice(dotIdx + 2).trim() : "";
      activeBlock = {
        header: body,
        testName,
        measuredLine,
        narrative,
        possibleExplanations: [],
        questions: [],
      };
    } else if (activeBlock) {
      if (trimmed.startsWith("What it measures:")) {
        activeBlock.whatItMeasures = trimmed.replace("What it measures:", "").trim();
      } else if (trimmed.startsWith("What this result means:")) {
        activeBlock.whatResultMeans = trimmed.replace("What this result means:", "").trim();
      } else if (trimmed.startsWith("Common general explanations:")) {
        activeBlock.possibleExplanations = trimmed
          .replace("Common general explanations:", "")
          .split(";")
          .map((s) => s.trim())
          .filter(Boolean);
      } else if (trimmed.startsWith("Before seeing your doctor:")) {
        activeBlock.precautions = trimmed.replace("Before seeing your doctor:", "").trim();
      } else if (trimmed.startsWith("When to seek care:")) {
        activeBlock.whenToSeekCare = trimmed.replace("When to seek care:", "").trim();
      } else if (trimmed.startsWith("Questions for your doctor:")) {
        activeBlock.questions = trimmed
          .replace("Questions for your doctor:", "")
          .split("|")
          .map((s) => s.trim())
          .filter(Boolean);
      } else if (rawLine.startsWith("- ")) {
        activeBlock.narrative = activeBlock.narrative
          ? `${activeBlock.narrative} ${trimmed.slice(2).trim()}`
          : trimmed.slice(2).trim();
      }
    }
  }
  if (activeBlock) abnormalBlocks.push(activeBlock);

  return {
    overallSummary: buckets.A.join(" ").trim(),
    abnormalBlocks,
    normalSummary: buckets.C.join(" ").trim(),
    historicalLines: buckets.D.map((l) => l.replace(/^-\s*/, "").trim()),
    importantObservations: buckets.E.map((l) => l.replace(/^-\s*/, "").trim()),
    discussionPoints: buckets.F.map((l) => l.replace(/^-\s*/, "").trim()),
    conclusion: buckets.G.join(" ").trim(),
  };
}

export function ExplanationSection({
  title,
  icon,
  children,
}: {
  title: string;
  icon?: React.ReactNode;
  children: React.ReactNode;
}) {
  return (
    <Card padding="md" className="space-y-2.5">
      <div className="flex items-center gap-2">
        {icon ? <span className="text-[var(--accent-text)]">{icon}</span> : null}
        <h3 className="text-base font-display font-medium m-0">{title}</h3>
      </div>
      <div className="text-sm text-[var(--text-secondary)] leading-relaxed">
        {children}
      </div>
    </Card>
  );
}

export function AbnormalFindingCard({
  block,
  finding,
  relatedNote,
}: {
  block: ParsedAbnormalBlock;
  finding?: ReportFindingItem;
  relatedNote?: string;
}) {
  const status: ResultStatus =
    finding?.status ??
    (/\bLOW\b/.test(block.measuredLine) ? "LOW" : "HIGH");

  return (
    <Card padding="lg" className="space-y-4 border-l-4 border-l-[var(--status-abnormal)]">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-lg font-display font-medium m-0 text-[var(--text-primary)]">
            {finding?.test_name ?? block.testName}
          </h3>
          {finding ? (
            <p className="text-sm text-[var(--text-secondary)] mt-1 mb-0 tabular-nums">
              Measured <strong className="text-[var(--text-primary)]">{finding.value_text} {finding.unit}</strong>{" "}
              · Reference: {finding.ref_original_text || "Not provided"}
            </p>
          ) : (
            <p className="text-sm text-[var(--text-secondary)] mt-1 mb-0">{block.measuredLine}</p>
          )}
        </div>
        <StatusChip status={status} />
      </div>

      {block.narrative ? (
        <p className="text-sm text-[var(--text-primary)] leading-relaxed m-0">
          {block.narrative}
        </p>
      ) : null}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4 pt-2 border-t border-[var(--border-subtle)]">
        {block.whatItMeasures ? (
          <div>
            <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)] mb-1 mt-0">
              What this test measures
            </h4>
            <p className="text-sm text-[var(--text-primary)] m-0 leading-relaxed">
              {block.whatItMeasures}
            </p>
          </div>
        ) : null}

        {block.whatResultMeans ? (
          <div>
            <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)] mb-1 mt-0">
              What this result means
            </h4>
            <p className="text-sm text-[var(--text-primary)] m-0 leading-relaxed">
              {block.whatResultMeans}
            </p>
          </div>
        ) : null}
      </div>

      {block.possibleExplanations.length > 0 ? (
        <div className="rounded-xl bg-[var(--bg-alt)]/60 p-4">
          <h4 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)] mb-2 mt-0">
            Possible general explanations (non-diagnostic)
          </h4>
          <ul className="list-disc pl-5 m-0 space-y-1 text-sm text-[var(--text-primary)]">
            {block.possibleExplanations.map((item, i) => (
              <li key={i}>{item}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {relatedNote ? (
        <p className="text-xs text-[var(--text-secondary)] m-0">
          <strong className="text-[var(--text-primary)]">Related findings:</strong> {relatedNote}
        </p>
      ) : null}

      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        {block.precautions ? (
          <div className="rounded-xl border border-[var(--border-subtle)] p-3.5">
            <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[var(--accent-text)] mb-1">
              <CheckCircle2 className="w-3.5 h-3.5" aria-hidden="true" />
              <span>Before meeting your doctor</span>
            </div>
            <p className="text-xs text-[var(--text-primary)] m-0 leading-relaxed">
              {block.precautions}
            </p>
          </div>
        ) : null}

        {block.whenToSeekCare ? (
          <div className="rounded-xl border border-[#E6CE9E] bg-[var(--status-borderline-bg)]/55 p-3.5">
            <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[var(--status-borderline-text)] mb-1">
              <AlertTriangle className="w-3.5 h-3.5" aria-hidden="true" />
              <span>When to seek medical attention</span>
            </div>
            <p className="text-xs text-[var(--text-primary)] m-0 leading-relaxed">
              {block.whenToSeekCare}
            </p>
          </div>
        ) : null}
      </div>

      {block.questions.length > 0 ? (
        <div className="pt-2 border-t border-[var(--border-subtle)]">
          <div className="flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)] mb-2">
            <HelpCircle className="w-3.5 h-3.5 text-[var(--accent-text)]" aria-hidden="true" />
            <span>Questions to ask your doctor</span>
          </div>
          <ul className="list-disc pl-5 m-0 space-y-1 text-sm text-[var(--text-primary)]">
            {block.questions.map((q, i) => (
              <li key={i}>{q}</li>
            ))}
          </ul>
        </div>
      ) : null}
    </Card>
  );
}

export function AgentStepper({ active }: { active: boolean }) {
  if (!active) return null;
  const steps = [
    "Assembling verified report context",
    "Checking medical knowledge & safety rules",
    "Validating factual grounding",
  ];
  return (
    <Card padding="sm" className="bg-[var(--accent-surface)]/50 border-[#CFD9CA]">
      <div className="flex items-center gap-2 text-xs font-semibold text-[var(--accent-text)] mb-2">
        <Stethoscope className="w-4 h-4 animate-pulse" aria-hidden="true" />
        <span>Generating grounded report-level explanation...</span>
      </div>
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
        {steps.map((step, i) => (
          <div
            key={step}
            className="text-xs text-[var(--text-secondary)] bg-[var(--bg-card)] rounded-lg px-3 py-2 border border-[var(--border-subtle)]"
          >
            {i + 1}. {step}
          </div>
        ))}
      </div>
    </Card>
  );
}
