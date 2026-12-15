import React, { useEffect, useState } from "react";
import { apiFetch } from "../api/client";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { PageHeader } from "../components/PageHeader";
import { ErrorState, LoadingState, MedicalDisclaimer } from "../components/States";
import type { HealthData, UserDataResetData, UserPublic } from "../types/api";

interface SettingsPageProps {
  user: UserPublic;
  onLogout: () => void;
  onDataReset: () => void;
}

export function SettingsPage({ user, onLogout, onDataReset }: SettingsPageProps) {
  const [health, setHealth] = useState<HealthData | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [resetOpen, setResetOpen] = useState(false);
  const [confirmCheck, setConfirmCheck] = useState(false);
  const [phrase, setPhrase] = useState("");
  const [resetting, setResetting] = useState(false);
  const [resetMsg, setResetMsg] = useState<string | null>(null);
  const [resetErr, setResetErr] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    (async () => {
      try {
        const h = await apiFetch<HealthData>("/api/v1/health");
        if (active) setHealth(h);
      } catch (err) {
        if (active)
          setError(err instanceof Error ? err.message : "Failed to load status.");
      } finally {
        if (active) setLoading(false);
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  async function handleReset(e: React.FormEvent) {
    e.preventDefault();
    if (resetting) return;
    setResetting(true);
    setResetErr(null);
    setResetMsg(null);
    try {
      await apiFetch<UserDataResetData>("/api/v1/user/data", {
        method: "DELETE",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          confirm: confirmCheck,
          confirmation_phrase: phrase,
        }),
      });
      setResetOpen(false);
      setConfirmCheck(false);
      setPhrase("");
      setResetMsg(
        "All LabBuddy workspace data has been permanently deleted. Your account remains active."
      );
      onDataReset();
    } catch (err) {
      setResetErr(err instanceof Error ? err.message : "Failed to reset data.");
    } finally {
      setResetting(false);
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="Settings"
        subtitle="Account details, session management, workspace data deletion, and application health."
      />

      <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
        <Card padding="md" className="space-y-3">
          <h2 className="text-lg font-display font-medium m-0">Account Information</h2>
          <dl className="text-sm space-y-2 m-0">
            <div className="flex justify-between gap-4 border-b border-[var(--border-subtle)] pb-2">
              <dt className="text-[var(--text-secondary)]">Name</dt>
              <dd className="font-medium m-0">{user.full_name}</dd>
            </div>
            <div className="flex justify-between gap-4 border-b border-[var(--border-subtle)] pb-2">
              <dt className="text-[var(--text-secondary)]">Email</dt>
              <dd className="font-medium m-0">{user.email}</dd>
            </div>
            <div className="flex justify-between gap-4">
              <dt className="text-[var(--text-secondary)]">User ID</dt>
              <dd className="font-mono text-xs m-0">{user.id}</dd>
            </div>
          </dl>
          <div className="pt-2">
            <Button variant="secondary" onClick={onLogout}>
              Sign Out of Session
            </Button>
          </div>
        </Card>

        <Card padding="md" className="space-y-3">
          <h2 className="text-lg font-display font-medium m-0">
            Application Information
          </h2>
          {loading ? <LoadingState message="Checking system health..." /> : null}
          {error ? <ErrorState message={error} /> : null}
          {health ? (
            <dl className="text-sm space-y-2 m-0">
              <div className="flex justify-between gap-4 border-b border-[var(--border-subtle)] pb-2">
                <dt className="text-[var(--text-secondary)]">Application</dt>
                <dd className="font-medium m-0">
                  {health.app_name} v{health.version} ({health.status})
                </dd>
              </div>
              <div className="flex justify-between gap-4 border-b border-[var(--border-subtle)] pb-2">
                <dt className="text-[var(--text-secondary)]">Clinical Database</dt>
                <dd className="font-medium m-0">{health.database}</dd>
              </div>
              {health.chat_database ? (
                <div className="flex justify-between gap-4 border-b border-[var(--border-subtle)] pb-2">
                  <dt className="text-[var(--text-secondary)]">Chat Session Database</dt>
                  <dd className="font-medium m-0">{health.chat_database}</dd>
                </div>
              ) : null}
              <div className="flex justify-between gap-4">
                <dt className="text-[var(--text-secondary)]">AI Explanation Service</dt>
                <dd className="font-medium m-0">
                  {health.ai_configured
                    ? "Configured"
                    : "Fallback-only (API key not set)"}
                </dd>
              </div>
            </dl>
          ) : null}
        </Card>
      </div>

      {/* Privacy / Data Deletion */}
      <Card padding="lg" className="space-y-4">
        <h2 className="text-lg font-display font-medium m-0">Data Management</h2>
        <p className="text-sm text-[var(--text-secondary)] m-0 leading-relaxed">
          Resetting your LabBuddy data will permanently delete all uploaded reports, extracted laboratory values, historical memory, AI explanations, and Ask LabBuddy conversation history. This action cannot be undone.
        </p>

        {resetMsg ? (
          <div
            role="status"
            className="rounded-xl border border-[#C5D8C9] bg-[var(--status-normal-bg)] px-4 py-3 text-sm text-[var(--status-normal-text)]"
          >
            {resetMsg}
          </div>
        ) : null}

        {!resetOpen ? (
          <div>
            <Button variant="danger" onClick={() => setResetOpen(true)}>
              Reset All My Data
            </Button>
          </div>
        ) : (
          <form onSubmit={(e) => void handleReset(e)} className="space-y-4 max-w-lg">
            <label className="flex items-start gap-2.5 text-xs text-[var(--text-primary)] cursor-pointer">
              <input
                type="checkbox"
                required
                checked={confirmCheck}
                onChange={(e) => setConfirmCheck(e.target.checked)}
                className="mt-0.5"
              />
              <span>
                I understand this permanently deletes all my LabBuddy workspace data.
              </span>
            </label>

            <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
              <span>
                Type <strong className="text-[var(--text-primary)]">DELETE MY DATA</strong> to confirm
              </span>
              <input
                type="text"
                required
                value={phrase}
                onChange={(e) => setPhrase(e.target.value)}
                placeholder="DELETE MY DATA"
                autoComplete="off"
                className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-page)] px-3.5 py-2 text-sm text-[var(--text-primary)]"
              />
            </label>

            {resetErr ? <ErrorState message={resetErr} /> : null}

            <div className="flex flex-wrap gap-2">
              <Button type="submit" variant="danger" disabled={resetting}>
                {resetting ? "Deleting..." : "Permanently Delete All My Data"}
              </Button>
              <Button
                type="button"
                variant="secondary"
                onClick={() => setResetOpen(false)}
              >
                Cancel
              </Button>
            </div>
          </form>
        )}
      </Card>

      <MedicalDisclaimer />
    </div>
  );
}
