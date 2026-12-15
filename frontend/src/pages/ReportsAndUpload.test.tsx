import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import * as apiClient from "../api/client";
import { DashboardPage } from "./DashboardPage";
import { ReportsPage } from "./ReportsPage";
import { UploadPage } from "./UploadPage";

describe("UploadPage, ReportsPage, and DashboardPage status integration", () => {
  beforeEach(() => {
    apiClient.clearStoredToken();
    apiClient.storeToken("tok_rep");
    vi.restoreAllMocks();
  });

  it("UploadPage shows verified, needs_review, unparsed counts and navigates to Review Queue", async () => {
    vi.spyOn(apiClient, "uploadWithProgress").mockResolvedValue({
      report: {
        id: 7,
        file_name: "mixed_panel.pdf",
        report_date: "2026-03-11",
        lab_name: "City Lab",
        processing_status: "needs_review",
        result_count: 5,
        verified_count: 3,
        needs_review_count: 2,
        unparsed_row_count: 1,
        abnormal_count: 1,
        is_excluded: false,
      },
      processing_status: "needs_review",
      extracted_count: 5,
      unparsed_row_count: 1,
    });

    const onUploaded = vi.fn();
    const { container } = render(<UploadPage onUploaded={onUploaded} />);

    const fileInput = container.querySelector('input[type="file"]') as HTMLInputElement;
    const pdf = new File(["%PDF-1.4"], "mixed_panel.pdf", { type: "application/pdf" });
    fireEvent.change(fileInput, { target: { files: [pdf] } });
    fireEvent.click(screen.getByRole("checkbox"));
    fireEvent.click(screen.getByRole("button", { name: /Upload & Process Report/i }));

    await waitFor(() => {
      expect(screen.getByText(/Needs Review: mixed_panel\.pdf/i)).toBeInTheDocument();
    });
    expect(screen.getByText("3 verified")).toBeInTheDocument();
    expect(screen.getByText("2 needs review")).toBeInTheDocument();
    expect(screen.getByText(/1 unparsed row\(s\)/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Review Unresolved Items/i }));
    expect(onUploaded).toHaveBeenCalledWith(7, "review");
  });

  it("ReportsPage distinguishes processed vs needs_review reports and links directly to review queue", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/v1/reports?page=1")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              items: [
                {
                  id: 9,
                  file_name: "march_labs.pdf",
                  report_date: "2026-03-12",
                  lab_name: "Central Diagnostics",
                  processing_status: "needs_review",
                  result_count: 4,
                  verified_count: 2,
                  needs_review_count: 2,
                  unparsed_row_count: 1,
                  abnormal_count: 1,
                  is_excluded: false,
                },
                {
                  id: 8,
                  file_name: "feb_labs.pdf",
                  report_date: "2026-02-10",
                  lab_name: "Central Diagnostics",
                  processing_status: "processed",
                  result_count: 3,
                  verified_count: 3,
                  needs_review_count: 0,
                  unparsed_row_count: 0,
                  abnormal_count: 0,
                  is_excluded: false,
                },
              ],
              total: 2,
              page: 1,
              page_size: 50,
            },
          }),
          { status: 200 }
        );
      }

      if (url.endsWith("/api/v1/reports/9")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              report: {
                id: 9,
                file_name: "march_labs.pdf",
                report_date: "2026-03-12",
                lab_name: "Central Diagnostics",
                processing_status: "needs_review",
                result_count: 4,
                verified_count: 2,
                needs_review_count: 2,
                unparsed_row_count: 1,
                abnormal_count: 1,
                is_excluded: false,
              },
              extracted_results: [
                {
                  id: 1,
                  report_id: 9,
                  report_date: "2026-03-12",
                  original_name: "Hemoglobin",
                  test_id: "CBC_HEMOGLOBIN",
                  display_name: "Hemoglobin",
                  value: 15.1,
                  value_text: "15.1",
                  unit: "g/dL",
                  unit_normalized: "g/dl",
                  value_canonical: 15.1,
                  ref_original_text: "13.0 - 17.0",
                  status: "NORMAL",
                  lab_flag: "",
                  is_lab_critical: false,
                  parse_status: "VERIFIED",
                  has_history: true,
                  history_count: 2,
                  derived_watch_state: "stable",
                  derived_streak_length: 0,
                },
                {
                  id: 2,
                  report_id: 9,
                  report_date: "2026-03-12",
                  original_name: "Mystery Marker",
                  test_id: null,
                  display_name: "Mystery Marker",
                  value: 99,
                  value_text: "99",
                  unit: "U/L",
                  unit_normalized: "u/l",
                  value_canonical: null,
                  ref_original_text: "",
                  status: "UNKNOWN",
                  lab_flag: "",
                  is_lab_critical: false,
                  parse_status: "NEEDS_REVIEW",
                  has_history: false,
                  history_count: 0,
                  derived_watch_state: null,
                  derived_streak_length: null,
                },
              ],
            },
          }),
          { status: 200 }
        );
      }

      return new Response(JSON.stringify({ success: true, data: {} }), { status: 200 });
    });

    vi.stubGlobal("fetch", fetchMock);
    const onSelectReport = vi.fn();
    const onNavigate = vi.fn();

    render(
      <ReportsPage
        selectedReportId={9}
        onSelectReport={onSelectReport}
        onNavigate={onNavigate}
        onOpenExplanations={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getAllByText("march_labs.pdf").length).toBeGreaterThanOrEqual(1);
    });

    expect(screen.getByText("Processed")).toBeInTheDocument();
    expect(screen.getAllByText("Needs Review").length).toBeGreaterThanOrEqual(2);
    expect(screen.queryByText(/verified test\(s\)/i)).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Review Unresolved Items/i }));
    expect(onSelectReport).toHaveBeenCalledWith(9);
    expect(onNavigate).toHaveBeenCalledWith("review");
  });

  it("ReportsPage renders error state cleanly when fetching fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            success: false,
            error: { code: "internal_error", detail: "Unable to fetch reports list" },
          }),
          { status: 500 }
        )
      )
    );

    render(
      <ReportsPage
        selectedReportId={null}
        onSelectReport={vi.fn()}
        onNavigate={vi.fn()}
        onOpenExplanations={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText(/Unable to fetch reports list/i)).toBeInTheDocument();
    });
  });

  it("DashboardPage renders pending human review alert and navigates to review queue", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (input: RequestInfo | URL) => {
        const url = String(input);
        if (url.endsWith("/api/v1/analytics/dashboard")) {
          return new Response(
            JSON.stringify({
              success: true,
              data: {
                total_reports: 2,
                latest_report_date: "2026-03-12",
                tracked_tests_count: 5,
                explanations_total: 1,
                explanations_stale: 0,
                high_results: [],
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
          return new Response(JSON.stringify({ success: true, data: [] }), { status: 200 });
        }
        if (url.includes("/api/v1/reports/review/queue")) {
          return new Response(
            JSON.stringify({
              success: true,
              data: {
                items: [],
                pagination: { page: 1, page_size: 1, total: 3, total_pages: 3 },
                reports_needing_review: 1,
                mappable_count: 2,
              },
            }),
            { status: 200 }
          );
        }
        return new Response(JSON.stringify({ success: true, data: {} }), { status: 200 });
      })
    );

    const onNavigate = vi.fn();
    render(
      <DashboardPage
        user={{
          id: "u1",
          email: "a@example.com",
          full_name: "Asha Rao",
          is_active: true,
          created_at: "2026-03-01T10:00:00Z",
        }}
        onNavigate={onNavigate}
        onSelectReport={vi.fn()}
        onSelectTest={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText(/Pending Human Review \(1 report\)/i)).toBeInTheDocument();
    });
    expect(screen.getByText(/3 unresolved observation\(s\) · 2 awaiting parameter confirmation/i)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: /Review Unresolved Items/i }));
    expect(onNavigate).toHaveBeenCalledWith("review");
  });
});
