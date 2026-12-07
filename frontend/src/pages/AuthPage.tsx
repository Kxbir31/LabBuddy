import React, { useState } from "react";
import { Activity, FileUp, ShieldCheck, Sparkles } from "lucide-react";
import { apiFetch, storeToken } from "../api/client";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { ErrorState, MedicalDisclaimer } from "../components/States";
import type { AuthTokenData, UserPublic } from "../types/api";

interface AuthPageProps {
  onAuthenticated: (user: UserPublic) => void;
}

export function AuthPage({ onAuthenticated }: AuthPageProps) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [fullName, setFullName] = useState("");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function handleSubmit(e: React.FormEvent) {
    e.preventDefault();
    if (submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      const endpoint =
        mode === "login" ? "/api/v1/auth/login" : "/api/v1/auth/register";
      const body =
        mode === "login"
          ? { email, password }
          : { full_name: fullName, email, password };
      const data = await apiFetch<AuthTokenData>(endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      storeToken(data.access_token);
      onAuthenticated(data.user);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Authentication failed.");
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="min-h-screen min-h-dvh bg-[var(--bg-page)] flex items-center justify-center px-4 py-10">
      <div className="w-full max-w-4xl grid grid-cols-1 lg:grid-cols-12 gap-8 items-center">
        {/* Calm Overview / Promise */}
        <div className="lg:col-span-6 space-y-6">
          <div>
            <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-[var(--accent-surface)] text-[var(--accent-text)] text-xs font-semibold mb-3">
              <span className="w-2 h-2 rounded-full bg-[var(--accent-primary)]" aria-hidden="true" />
              <span>Private Longitudinal Lab Companion</span>
            </div>
            <h1 className="text-3xl sm:text-4xl font-display font-medium text-[var(--text-primary)] m-0 leading-tight">
              Understand your laboratory reports calmly, over time.
            </h1>
            <p className="text-sm text-[var(--text-secondary)] mt-3 mb-0 leading-relaxed">
              LabBuddy extracts verified values from digital laboratory PDFs, tracks changes across visits, and explains abnormal findings in plain, grounded language.
            </p>
          </div>

          <div className="space-y-3">
            {[
              {
                Icon: FileUp,
                title: "1. Upload",
                desc: "Bring your digital laboratory PDFs into your private workspace.",
              },
              {
                Icon: Sparkles,
                title: "2. Analyse",
                desc: "Review verified results alongside grounded, non-diagnostic AI explanations.",
              },
              {
                Icon: Activity,
                title: "3. Understand over time",
                desc: "Track longitudinal shifts across reports with consistent units.",
              },
            ].map(({ Icon, title, desc }) => (
              <div
                key={title}
                className="flex items-start gap-3 rounded-xl bg-[var(--bg-card)] border border-[var(--border-subtle)] p-3.5"
              >
                <Icon className="w-4 h-4 mt-0.5 text-[var(--accent-text)] shrink-0" aria-hidden="true" />
                <div>
                  <div className="text-sm font-semibold text-[var(--text-primary)]">{title}</div>
                  <div className="text-xs text-[var(--text-secondary)]">{desc}</div>
                </div>
              </div>
            ))}
          </div>

          <div className="flex items-start gap-2 text-xs text-[var(--text-secondary)]">
            <ShieldCheck className="w-4 h-4 mt-0.5 text-[var(--accent-text)] shrink-0" aria-hidden="true" />
            <span>
              Your reports are isolated to your account. LabBuddy never diagnoses conditions or prescribes treatments.
            </span>
          </div>
        </div>

        {/* Auth Card */}
        <div className="lg:col-span-6">
          <Card padding="lg" className="space-y-5">
            <div className="flex border-b border-[var(--border-subtle)] gap-2" role="tablist">
              <button
                type="button"
                role="tab"
                aria-selected={mode === "login"}
                onClick={() => {
                  setMode("login");
                  setError(null);
                }}
                className={`pb-2.5 px-3 text-sm font-medium border-b-2 transition-colors cursor-pointer ${
                  mode === "login"
                    ? "border-[var(--accent-hover)] text-[var(--text-primary)]"
                    : "border-transparent text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                Sign In
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={mode === "register"}
                onClick={() => {
                  setMode("register");
                  setError(null);
                }}
                className={`pb-2.5 px-3 text-sm font-medium border-b-2 transition-colors cursor-pointer ${
                  mode === "register"
                    ? "border-[var(--accent-hover)] text-[var(--text-primary)]"
                    : "border-transparent text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                }`}
              >
                Create Account
              </button>
            </div>

            <form onSubmit={handleSubmit} className="space-y-4">
              {mode === "register" ? (
                <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
                  <span>Full Name</span>
                  <input
                    type="text"
                    required
                    value={fullName}
                    onChange={(e) => setFullName(e.target.value)}
                    autoComplete="name"
                    className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-page)] px-3.5 py-2.5 text-sm text-[var(--text-primary)]"
                  />
                </label>
              ) : null}

              <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
                <span>Email</span>
                <input
                  type="email"
                  required
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  autoComplete="email"
                  className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-page)] px-3.5 py-2.5 text-sm text-[var(--text-primary)]"
                />
              </label>

              <label className="flex flex-col gap-1.5 text-xs font-medium text-[var(--text-secondary)]">
                <span>Password {mode === "register" ? "(minimum 8 characters)" : ""}</span>
                <input
                  type="password"
                  required
                  minLength={8}
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete={mode === "login" ? "current-password" : "new-password"}
                  className="rounded-xl border border-[var(--border-subtle)] bg-[var(--bg-page)] px-3.5 py-2.5 text-sm text-[var(--text-primary)]"
                />
              </label>

              {error ? <ErrorState message={error} /> : null}

              <Button type="submit" fullWidth size="lg" disabled={submitting}>
                {submitting
                  ? "Please wait..."
                  : mode === "login"
                    ? "Sign In"
                    : "Create Account"}
              </Button>
            </form>

            <MedicalDisclaimer />
          </Card>
        </div>
      </div>
    </div>
  );
}
