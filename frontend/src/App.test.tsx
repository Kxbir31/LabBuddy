import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import App from "./App";
import { AppShell } from "./components/AppShell";
import { StatusChip } from "./components/StatusChip";
import { UploadZone } from "./components/UploadZone";
import { PrivacyEthicsPage } from "./pages/PrivacyEthicsPage";
import { storeToken, clearStoredToken } from "./api/client";

const mockUser = {
  id: "u1",
  email: "patient@example.com",
  full_name: "Asha Rao",
  is_active: true,
  created_at: "2026-03-01T10:00:00Z",
};

describe("Phase 7 Frontend Components & Flows", () => {
  beforeEach(() => {
    clearStoredToken();
    vi.restoreAllMocks();
  });

  it("renders fixed desktop sidebar and opens/closes mobile drawer with Escape", () => {
    const onNavigate = vi.fn();
    render(
      <AppShell
        activeRoute="dashboard"
        onNavigate={onNavigate}
        user={mockUser}
        onLogout={vi.fn()}
      >
        <div style={{ height: "3000px" }}>Very long report content</div>
      </AppShell>
    );

    const desktopSidebar = screen.getByLabelText("Desktop sidebar");
    expect(desktopSidebar.className).toContain("fixed");
    expect(desktopSidebar.className).toContain("top-0");
    expect(desktopSidebar.className).toContain("left-0");
    expect(desktopSidebar.className).toContain("h-dvh");

    // Open mobile drawer
    const openBtn = screen.getByLabelText("Open navigation menu");
    fireEvent.click(openBtn);
    expect(screen.getByRole("dialog", { name: "Mobile navigation drawer" })).toBeInTheDocument();
    expect(document.body.style.overflow).toBe("hidden");

    // Close on Escape
    fireEvent.keyDown(window, { key: "Escape" });
    expect(screen.queryByRole("dialog", { name: "Mobile navigation drawer" })).not.toBeInTheDocument();
    expect(document.body.style.overflow).toBe("");

    // Navigate via sidebar
    fireEvent.click(screen.getByRole("button", { name: "AI Explanations" }));
    expect(onNavigate).toHaveBeenCalledWith("explanations");
  });

  it("renders StatusChip with explicit text labels for HIGH, LOW, NORMAL, UNKNOWN", () => {
    render(
      <div>
        <StatusChip status="HIGH" />
        <StatusChip status="LOW" />
        <StatusChip status="NORMAL" />
        <StatusChip status="UNKNOWN" />
      </div>
    );
    expect(screen.getByText("HIGH")).toBeInTheDocument();
    expect(screen.getByText("LOW")).toBeInTheDocument();
    expect(screen.getByText("NORMAL")).toBeInTheDocument();
    expect(screen.getByText("UNKNOWN")).toBeInTheDocument();
  });

  it("validates PDF-only, consent, and duplicate submission in UploadZone", () => {
    const onSubmit = vi.fn();
    const { container } = render(
      <UploadZone uploading={false} uploadProgress={null} onSubmit={onSubmit} />
    );

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const badFile = new File(["hello"], "notes.txt", { type: "text/plain" });
    fireEvent.change(fileInput, { target: { files: [badFile] } });
    expect(screen.getByRole("alert")).toHaveTextContent("Only digital PDF files");

    const goodPdf = new File(["%PDF-1.4"], "cbc.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [goodPdf] } });
    fireEvent.click(screen.getByRole("button", { name: "Upload & Process Report" }));
    expect(screen.getByRole("alert")).toHaveTextContent("confirm consent");

    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: "Upload & Process Report" }));
    expect(onSubmit).toHaveBeenCalledTimes(1);
  });

  it("exposes honest unavailable export state in PrivacyEthicsPage", () => {
    const onNav = vi.fn();
    render(<PrivacyEthicsPage onNavigate={onNav} />);
    expect(screen.getByRole("button", { name: "Export Unavailable" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Manage Deletion in Settings" }));
    expect(onNav).toHaveBeenCalledWith("settings");
  });

  it("renders structured report-level explanation and hides raw warnings", async () => {
    storeToken("tok_123");
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/api/v1/auth/me")) {
        return new Response(JSON.stringify({ success: true, data: mockUser }), { status: 200 });
      }
      if (url.endsWith("/api/v1/analytics/dashboard")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              total_reports: 1,
              latest_report_date: "2026-03-15",
              tracked_tests_count: 11,
              explanations_total: 1,
              explanations_stale: 0,
              high_results: [
                {
                  test_id: "CBC_RDW_SD",
                  test_name: "RDW-SD",
                  value_text: "50.2",
                  unit: "fL",
                  ref_original_text: "39.0 - 46.0",
                  status: "HIGH",
                  report_date: "2026-03-15",
                },
              ],
              low_results: [],
              other_results: [],
              normal_results: [],
              available_trends: [],
            },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/explanations/reports")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: [
              {
                report_id: 1,
                report_label: "Lab Report 1",
                file_name: "cbc.pdf",
                report_date: "2026-03-15",
                lab_name: "Audit Lab",
                is_excluded: false,
                result_count: 11,
                abnormal_count: 1,
                high_count: 1,
                low_count: 0,
                has_explanation: true,
                latest_source: "DETERMINISTIC_FALLBACK",
                latest_is_stale: false,
              },
            ],
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/explanations/reports/1")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              report_id: 1,
              report_label: "Lab Report 1",
              file_name: "cbc.pdf",
              report_date: "2026-03-15",
              lab_name: "Audit Lab",
              is_excluded: false,
              high_findings: [
                {
                  test_id: "CBC_RDW_SD",
                  test_name: "RDW-SD",
                  value: 50.2,
                  value_text: "50.2",
                  unit: "fL",
                  ref_original_text: "39.0 - 46.0",
                  status: "HIGH",
                  is_lab_critical: false,
                },
              ],
              low_findings: [],
              other_findings: [],
              normal_findings: [],
              latest_explanation: {
                id: 10,
                report_id: 1,
                report_label: "Lab Report 1",
                summary_text: [
                  "A. Overall Summary",
                  "Lab Report 1 contains 11 verified results.",
                  "B. Abnormal Findings",
                  "- RDW-SD: 50.2 fL (Reference: 39.0 - 46.0) — HIGH. RDW-SD was 50.2 fL.",
                  "  What it measures: Measures red blood cell size variation.",
                  "  What this result means: Above the printed reference range.",
                  "  Common general explanations: Early iron deficiency; Vitamin B12 deficiency",
                  "  Before seeing your doctor: Avoid self-supplementing before testing.",
                  "  When to seek care: Seek care for severe fatigue.",
                  "  Questions for your doctor: Should we check ferritin?",
                  "C. Normal Findings",
                  "10 measurements were within their printed reference ranges.",
                ].join("\n"),
                source: "DETERMINISTIC_FALLBACK",
                retried: true,
                validation_status: "INVALID",
                warnings: [{ message: "INTERNAL_RAW_VALIDATOR_WARNING" }],
                patient_limitations: [
                  "Automated AI narrative validation fell back to deterministic mode.",
                ],
                findings: [],
                report_ids: [1],
                is_stale: false,
                created_at: "2026-03-15T10:00:00Z",
                disclaimer: "Informational only. Consult a qualified clinician.",
              },
              explanation_history: [],
              disclaimer: "Informational only. Consult a qualified clinician.",
            },
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ success: true, data: {} }), { status: 200 });
    });

    vi.stubGlobal("fetch", fetchMock);
    render(<App />);

    await waitFor(() => {
      expect(screen.getByText(/Welcome back, Asha/i)).toBeInTheDocument();
    });

    fireEvent.click(screen.getByRole("button", { name: "AI Explanations" }));

    await waitFor(() => {
      expect(screen.getByText("Deterministic Reference Summary")).toBeInTheDocument();
    });
    expect(screen.getByText("Measures red blood cell size variation.")).toBeInTheDocument();
    expect(screen.getByText("Should we check ferritin?")).toBeInTheDocument();
    expect(screen.queryByText("INTERNAL_RAW_VALIDATOR_WARNING")).not.toBeInTheDocument();
  });
});
