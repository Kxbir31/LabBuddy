import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { storeToken, clearStoredToken } from "../api/client";
import { ReviewQueuePage } from "./ReviewQueuePage";

describe("ReviewQueuePage", () => {
  beforeEach(() => {
    clearStoredToken();
    storeToken("tok_review");
    vi.restoreAllMocks();
  });

  it("loads queue, supports report filtering, manual search, unparsed rows, and parameter confirmation", async () => {
    let resolved = false;
    const calledUrls: string[] = [];

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calledUrls.push(url);

      if (url.includes("/api/v1/reports/review/queue")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              items: resolved
                ? []
                : [
                    {
                      report_id: 12,
                      report_date: "2026-03-10",
                      file_name: "panel_march.pdf",
                      lab_name: "Metro Lab",
                      processing_status: "needs_review",
                      result_id: 101,
                      original_name: "Hb%",
                      parameter_id: null,
                      canonical_name: null,
                      value: 13.4,
                      value_text: "13.4",
                      unit: "g/dL",
                      ref_original_text: "13.0 - 17.0",
                      status: "NORMAL",
                      lab_flag: "",
                      parse_status: "NEEDS_REVIEW",
                      review_reasons: ["UNMAPPED_TEST_NAME"],
                      source_page: 1,
                      source_position: 2,
                      source_method: "TABLE",
                      source_raw_text: "Hb% 13.4 g/dL",
                      can_confirm_parameter: true,
                      suggested_parameters: [
                        {
                          parameter_id: "CBC_HEMOGLOBIN",
                          canonical_name: "Hemoglobin",
                          category: "CBC",
                          canonical_unit: "g/dL",
                          aliases: ["Hb"],
                          supported_units: ["g/dL", "g/L"],
                        },
                      ],
                    },
                    {
                      report_id: 12,
                      report_date: "2026-03-10",
                      file_name: "panel_march.pdf",
                      lab_name: "Metro Lab",
                      processing_status: "needs_review",
                      result_id: 102,
                      original_name: "Ferritin",
                      parameter_id: "IRON_FERRITIN",
                      canonical_name: "Ferritin",
                      value: 45,
                      value_text: "45",
                      unit: "ng/mL",
                      ref_original_text: "",
                      status: "UNKNOWN",
                      lab_flag: "",
                      parse_status: "NEEDS_REVIEW",
                      review_reasons: ["MISSING_RANGE"],
                      source_page: 1,
                      source_position: 3,
                      source_method: "TABLE",
                      source_raw_text: "Ferritin 45 ng/mL",
                      can_confirm_parameter: false,
                      suggested_parameters: [],
                    },
                  ],
              pagination: { page: 1, page_size: 50, total: resolved ? 0 : 2, total_pages: 1 },
              reports_needing_review: 1,
              mappable_count: resolved ? 0 : 1,
            },
          }),
          { status: 200 }
        );
      }

      if (url.endsWith("/api/v1/reports/12/review")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              report: {
                id: 12,
                file_name: "panel_march.pdf",
                report_date: "2026-03-10",
                lab_name: "Metro Lab",
                processing_status: "needs_review",
                result_count: 2,
                verified_count: resolved ? 1 : 0,
                needs_review_count: resolved ? 1 : 2,
                unparsed_row_count: 1,
                abnormal_count: 0,
                is_excluded: false,
              },
              processing_status: "needs_review",
              items: [],
              unparsed_rows: [
                {
                  page_number: 1,
                  position: 4,
                  method: "TEXT",
                  raw_text: "Garbled row ???",
                },
              ],
              review_events: [],
            },
          }),
          { status: 200 }
        );
      }

      if (url.includes("/api/v1/reports/parameters/search")) {
        return new Response(
          JSON.stringify({
            success: true,
            data: [
              {
                parameter_id: "CBC_RBC",
                canonical_name: "Red Blood Cell Count",
                category: "CBC",
                canonical_unit: "M/uL",
                aliases: ["RBC"],
                supported_units: ["M/uL"],
              },
            ],
          }),
          { status: 200 }
        );
      }

      if (
        url.endsWith("/api/v1/reports/12/results/101/resolve") &&
        init?.method === "POST"
      ) {
        resolved = true;
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              result: {},
              review_event: {
                id: 1,
                result_id: 101,
                report_id: 12,
                previous_parameter_id: null,
                new_parameter_id: "CBC_HEMOGLOBIN",
                previous_parse_status: "NEEDS_REVIEW",
                new_parse_status: "VERIFIED",
                previous_review_reasons: ["UNMAPPED_TEST_NAME"],
                new_review_reasons: [],
                reviewer_note: "Verified Hb%",
                reviewed_at: "2026-03-10T10:00:00Z",
              },
              processing_status: "needs_review",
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
      <ReviewQueuePage
        selectedReportId={12}
        onSelectReport={onSelectReport}
        onNavigate={onNavigate}
      />
    );

    await waitFor(() => {
      expect(screen.getByText("Hb%")).toBeInTheDocument();
    });

    // Report filter & unparsed rows banner shown cleanly.
    expect(calledUrls.some((u) => u.includes("report_id=12"))).toBe(true);
    expect(screen.getByText(/panel_march\.pdf \(Report #12\)/)).toBeInTheDocument();
    expect(screen.getByText(/1 unparsed extraction row\(s\)/)).toBeInTheDocument();
    expect(screen.getByText("Identity Known — Validation Issues Remain")).toBeInTheDocument();

    // Manual parameter search triggers query.
    fireEvent.change(screen.getByPlaceholderText(/Filter registry by name/i), {
      target: { value: "RBC" },
    });
    await waitFor(() => {
      expect(calledUrls.some((u) => u.includes("/parameters/search?q=RBC"))).toBe(true);
    });

    // Select candidate & confirm mapping.
    fireEvent.change(screen.getByRole("combobox"), {
      target: { value: "CBC_HEMOGLOBIN" },
    });
    fireEvent.change(screen.getByPlaceholderText(/Optional reviewer note/i), {
      target: { value: "Verified Hb%" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Confirm Mapping/i }));

    await waitFor(() => {
      expect(screen.getByText(/Confirmed "Hb%" -> CBC_HEMOGLOBIN \(VERIFIED\)/)).toBeInTheDocument();
    });
  });

  it("renders error state and allows retry when queue loading fails", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/api/v1/reports/review/queue")) {
        return new Response(
          JSON.stringify({
            success: false,
            error: { code: "internal_error", detail: "Queue temporarily unavailable" },
          }),
          { status: 500 }
        );
      }
      return new Response(JSON.stringify({ success: true, data: [] }), { status: 200 });
    });
    vi.stubGlobal("fetch", fetchMock);

    render(
      <ReviewQueuePage
        selectedReportId={null}
        onSelectReport={vi.fn()}
        onNavigate={vi.fn()}
      />
    );

    await waitFor(() => {
      expect(screen.getByText(/Queue temporarily unavailable/i)).toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.queryByText(/All extracted laboratory results in this scope are verified/i)).not.toBeInTheDocument();
  });
});
