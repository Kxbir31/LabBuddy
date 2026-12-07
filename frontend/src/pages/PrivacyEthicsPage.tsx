import { Download, Lock, ShieldCheck, Trash2 } from "lucide-react";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { PageHeader } from "../components/PageHeader";
import { MedicalDisclaimer } from "../components/States";

interface PrivacyEthicsPageProps {
  onNavigate: (route: NavRoute) => void;
}

export function PrivacyEthicsPage({ onNavigate }: PrivacyEthicsPageProps) {
  return (
    <div className="space-y-6">
      <PageHeader
        title="Privacy & Ethics"
        subtitle="How LabBuddy stores your laboratory records, isolates your account, and keeps AI explanations strictly grounded and non-diagnostic."
      />

      <div className="grid grid-cols-1 md:grid-cols-2 gap-5">
        <Card padding="md" className="space-y-2.5">
          <div className="flex items-center gap-2 text-[var(--accent-text)]">
            <Lock className="w-4 h-4" aria-hidden="true" />
            <h2 className="text-lg font-display font-medium m-0">
              What Data Is Stored &amp; Why
            </h2>
          </div>
          <p className="text-sm text-[var(--text-secondary)] m-0 leading-relaxed">
            LabBuddy stores your uploaded report metadata, extracted test names, numeric values, units, printed reference ranges, longitudinal transitions, and generated explanations in an account-scoped SQLite database. Every record is tied to your authenticated user ID so no other user can view or query your reports.
          </p>
        </Card>

        <Card padding="md" className="space-y-2.5">
          <div className="flex items-center gap-2 text-[var(--accent-text)]">
            <ShieldCheck className="w-4 h-4" aria-hidden="true" />
            <h2 className="text-lg font-display font-medium m-0">
              What AI Does &amp; Does Not Do
            </h2>
          </div>
          <p className="text-sm text-[var(--text-secondary)] m-0 leading-relaxed">
            AI is used only to translate verified laboratory facts and curated educational references into plain language. Deterministic claim validation blocks cross-test number transfer, invented trends, diagnoses, and medication advice. LabBuddy never replaces a qualified healthcare professional.
          </p>
        </Card>
      </div>

      <Card padding="lg" className="space-y-4">
        <h2 className="text-lg font-display font-medium m-0">Your Data Controls</h2>

        <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
          <div className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-alt)]/50 p-4 space-y-2">
            <div className="flex items-center gap-2 text-sm font-semibold text-[var(--text-primary)]">
              <Download className="w-4 h-4 text-[var(--text-secondary)]" aria-hidden="true" />
              <span>Download My Data</span>
            </div>
            <p className="text-xs text-[var(--text-secondary)] m-0 leading-relaxed">
              Full workspace archive export is not yet available in this backend version. You can view every extracted result and explanation directly in Lab Reports and AI Explanations.
            </p>
            <Button size="sm" variant="secondary" disabled>
              Export Unavailable
            </Button>
          </div>

          <div className="rounded-xl border border-[#E3BFB7] bg-[var(--status-abnormal-bg)]/45 p-4 space-y-2">
            <div className="flex items-center gap-2 text-sm font-semibold text-[var(--status-abnormal-text)]">
              <Trash2 className="w-4 h-4" aria-hidden="true" />
              <span>Delete My Data</span>
            </div>
            <p className="text-xs text-[var(--text-secondary)] m-0 leading-relaxed">
              You can delete individual reports from Lab Reports, or permanently erase all reports, results, memory, and explanations from Settings with explicit confirmation.
            </p>
            <Button
              size="sm"
              variant="danger"
              onClick={() => onNavigate("settings")}
            >
              Manage Deletion in Settings
            </Button>
          </div>
        </div>
      </Card>

      <MedicalDisclaimer />
    </div>
  );
}
