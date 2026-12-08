import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import App from "./App";
import { AppShell } from "./components/AppShell";
import { EmptyTrendState } from "./components/EmptyTrendState";
import { HistoricalTooltip } from "./components/HistoricalTooltip";
import { StatusChip } from "./components/StatusChip";
import { TrendChartCard } from "./components/TrendChartCard";
import { UploadZone } from "./components/UploadZone";
import { PrivacyEthicsPage } from "./pages/PrivacyEthicsPage";
import type { TrendSummaryItem } from "./types/api";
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

  it("renders TrendChartCard with multi-observation progression, single observation, and unit mismatch", () => {
    const onViewHistory = vi.fn();
    const hbTrend: TrendSummaryItem = {
      test_id: "CBC_HEMOGLOBIN",
      test_name: "Hemoglobin",
      times_seen: 3,
      current_status: "NORMAL",
      watch_state: "returned_to_normal",
      latest_date: "2026-11-30",
      has_stale_explanation: false,
      latest_value: 15.0,
      latest_value_text: "15.0",
      previous_value: 14.1,
      previous_date: "2026-09-15",
      unit: "g/dL",
      canonical_unit: "g/dl",
      ref_original_text: "13.0 - 17.0",
      ref_low: 13.0,
      ref_high: 17.0,
      reference_range_consistent: true,
      unit_mismatch: false,
      comparable_change: true,
      absolute_change: 0.9,
      percent_change: 6.38,
      lowest_value: 11.2,
      highest_value: 15.0,
      priority_rank: 3,
      observations: [
        {
          report_id: 1,
          file_name: "rep1.pdf",
          report_date: "2026-08-01",
          value: 11.2,
          value_canonical: 11.2,
          unit: "g/dL",
          unit_normalized: "g/dl",
          ref_original_text: "13.0 - 17.0",
          ref_low_canonical: 13.0,
          ref_high_canonical: 17.0,
          status: "LOW",
        },
        {
          report_id: 2,
          file_name: "rep2.pdf",
          report_date: "2026-09-15",
          value: 14.1,
          value_canonical: 14.1,
          unit: "g/dL",
          unit_normalized: "g/dl",
          ref_original_text: "13.0 - 17.0",
          ref_low_canonical: 13.0,
          ref_high_canonical: 17.0,
          status: "NORMAL",
        },
        {
          report_id: 3,
          file_name: "rep3.pdf",
          report_date: "2026-11-30",
          value: 15.0,
          value_canonical: 15.0,
          unit: "g/dL",
          unit_normalized: "g/dl",
          ref_original_text: "13.0 - 17.0",
          ref_low_canonical: 13.0,
          ref_high_canonical: 17.0,
          status: "NORMAL",
        },
      ],
    };

    const singleObs: TrendSummaryItem = {
      ...hbTrend,
      test_id: "CBC_RDW_SD",
      test_name: "RDW-SD",
      times_seen: 1,
      current_status: "HIGH",
      latest_value: 50.2,
      latest_value_text: "50.2",
      previous_value: null,
      previous_date: null,
      unit: "fL",
      observations: [hbTrend.observations[0]],
    };

    const mismatchObs: TrendSummaryItem = {
      ...hbTrend,
      test_id: "SERUM_IRON",
      test_name: "Serum Iron",
      times_seen: 2,
      unit_mismatch: true,
      comparable_change: false,
      absolute_change: null,
      percent_change: null,
      observations: [
        { ...hbTrend.observations[0], value: 80, value_canonical: 80, unit: "ug/dL" },
        { ...hbTrend.observations[1], value: 14, value_canonical: 14, unit: "umol/L" },
      ],
    };

    render(
      <div>
        <TrendChartCard item={hbTrend} onViewHistory={onViewHistory} />
        <TrendChartCard item={singleObs} onViewHistory={onViewHistory} />
        <TrendChartCard item={mismatchObs} onViewHistory={onViewHistory} />
        <EmptyTrendState />
      </div>
    );

    expect(screen.getByText("Hemoglobin")).toBeInTheDocument();
    expect(screen.getByText("3 Observations")).toBeInTheDocument();
    expect(
      screen.getByText(/Changed by \+0.9 g\/dL \(\+6.38%\) since previous observation\./)
    ).toBeInTheDocument();
    expect(screen.getByText(/11.2 – 15 g\/dL/)).toBeInTheDocument();

    expect(screen.getByText("1 Observation")).toBeInTheDocument();
    expect(
      screen.getByText("More reports are needed to establish a trend.")
    ).toBeInTheDocument();

    expect(
      screen.getByText("Incompatible units recorded across reports")
    ).toBeInTheDocument();
    expect(screen.getByText("No longitudinal trends yet")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: /View Full History/i })[0]);
    expect(onViewHistory).toHaveBeenCalledWith("CBC_HEMOGLOBIN");
  });

  it("renders HistoricalTooltip with value, date, reference range, and source report", () => {
    render(
      <HistoricalTooltip
        active
        markerName="Hemoglobin"
        payload={[
          {
            payload: {
              report_id: 1,
              file_name: "august_cbc.pdf",
              report_date: "2026-08-01",
              value: 11.2,
              value_canonical: 11.2,
              unit: "g/dL",
              unit_normalized: "g/dl",
              ref_original_text: "13.0 - 17.0",
              ref_low_canonical: 13.0,
              ref_high_canonical: 17.0,
              status: "LOW",
            },
          },
        ]}
      />
    );
    expect(screen.getByText("Hemoglobin")).toBeInTheDocument();
    expect(screen.getByText("11.2 g/dL")).toBeInTheDocument();
    expect(screen.getByText("LOW")).toBeInTheDocument();
    expect(screen.getByText("Date: 2026-08-01")).toBeInTheDocument();
    expect(screen.getByText("Reference: 13.0 - 17.0")).toBeInTheDocument();
    expect(screen.getByText("Source: august_cbc.pdf")).toBeInTheDocument();
  });
});
