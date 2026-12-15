import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { storeToken, clearStoredToken } from "../api/client";
import { ChatPage } from "./ChatPage";

describe("ChatPage", () => {
  beforeEach(() => {
    clearStoredToken();
    storeToken("tok_chat");
    vi.restoreAllMocks();
  });

  it("handles session creation, listing, switching, messaging, warnings, limitations, and deletion", async () => {
    const sessions = [
      {
        session_id: "s1",
        updated_at: "2026-03-10T10:00:00Z",
        message_count: 2,
        preview: "Earlier hemoglobin question",
      },
    ];
    const messagesBySession: Record<string, Array<{ role: "user" | "assistant"; content: string; timestamp: string }>> = {
      s1: [
        { role: "user", content: "Show my hemoglobin", timestamp: "2026-03-10T10:00:00Z" },
        {
          role: "assistant",
          content: "Your Hemoglobin is 14.1 g/dL on 2026-03-10.",
          timestamp: "2026-03-10T10:00:01Z",
        },
      ],
    };

    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method || "GET";

      if (url.endsWith("/api/v1/chat/sessions") && method === "GET") {
        return new Response(JSON.stringify({ success: true, data: [...sessions] }), {
          status: 200,
        });
      }

      if (url.endsWith("/api/v1/chat/sessions") && method === "POST") {
        const created = {
          session_id: "s2",
          updated_at: "2026-03-10T11:00:00Z",
          message_count: 0,
          preview: "New conversation",
        };
        sessions.unshift(created);
        messagesBySession.s2 = [];
        return new Response(JSON.stringify({ success: true, data: created }), {
          status: 201,
        });
      }

      if (url.endsWith("/api/v1/chat/sessions/s1") && method === "GET") {
        return new Response(
          JSON.stringify({
            success: true,
            data: { session_id: "s1", messages: messagesBySession.s1 },
          }),
          { status: 200 }
        );
      }

      if (url.endsWith("/api/v1/chat/sessions/s2") && method === "GET") {
        return new Response(
          JSON.stringify({
            success: true,
            data: { session_id: "s2", messages: messagesBySession.s2 },
          }),
          { status: 200 }
        );
      }

      if (url.endsWith("/api/v1/chat/sessions/s2/messages") && method === "POST") {
        return new Response(
          JSON.stringify({
            success: true,
            data: {
              session_id: "s2",
              reply: "Verified record: Hemoglobin was 14.1 g/dL (NORMAL).",
              grounding_status: "WARNING",
              grounding_warnings: ["Replaced unsupported extrapolation."],
              tool_provenance: [
                { tool_name: "get_parameter_history", arguments: { parameter_id: "CBC_HEMOGLOBIN" } },
              ],
              limitations: ["1 excluded report omitted."],
              timestamp: "2026-03-10T11:01:00Z",
            },
          }),
          { status: 200 }
        );
      }

      if (url.endsWith("/api/v1/chat/sessions/s2") && method === "DELETE") {
        const idx = sessions.findIndex((s) => s.session_id === "s2");
        if (idx >= 0) sessions.splice(idx, 1);
        return new Response(JSON.stringify({ success: true, data: { deleted: true } }), {
          status: 200,
        });
      }

      return new Response(JSON.stringify({ success: true, data: {} }), { status: 200 });
    });

    vi.stubGlobal("fetch", fetchMock);

    render(<ChatPage onNavigate={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText("Earlier hemoglobin question")).toBeInTheDocument();
      expect(
        screen.getByText("Your Hemoglobin is 14.1 g/dL on 2026-03-10.")
      ).toBeInTheDocument();
    });

    // Create a new session.
    fireEvent.click(screen.getByRole("button", { name: /New Conversation/i }));
    await waitFor(() => {
      expect(screen.getByText("Ask about your lab history")).toBeInTheDocument();
    });

    // Submit message in s2 and inspect grounding warning & limitations.
    fireEvent.change(
      screen.getByPlaceholderText(/Ask a question about your lab trends/i),
      { target: { value: "Compare my hemoglobin" } }
    );
    fireEvent.click(screen.getByRole("button", { name: /Send/i }));

    await waitFor(() => {
      expect(
        screen.getByText("Verified record: Hemoglobin was 14.1 g/dL (NORMAL).")
      ).toBeInTheDocument();
    });
    expect(
      screen.getByText(/Grounding notice: Response was adjusted/i)
    ).toBeInTheDocument();
    expect(screen.getByText(/Sources: get_parameter_history/i)).toBeInTheDocument();
    expect(screen.getByText(/Limitations: 1 excluded report omitted\./i)).toBeInTheDocument();

    // Switch back to s1.
    fireEvent.click(screen.getByRole("button", { name: "Earlier hemoglobin question" }));
    await waitFor(() => {
      expect(
        screen.getByText("Your Hemoglobin is 14.1 g/dL on 2026-03-10.")
      ).toBeInTheDocument();
    });

    // Delete first listed session (s2).
    const deleteBtns = screen.getAllByRole("button", { name: "Delete conversation" });
    fireEvent.click(deleteBtns[0]);
    await waitFor(() => {
      expect(screen.queryByText("New conversation")).not.toBeInTheDocument();
    });
  });

  it("displays an error when chat session loading fails", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () =>
        new Response(
          JSON.stringify({
            success: false,
            error: { code: "internal_error", detail: "Chat service offline" },
          }),
          { status: 503 }
        )
      )
    );

    render(<ChatPage onNavigate={vi.fn()} />);

    await waitFor(() => {
      expect(screen.getByText(/Chat service offline/i)).toBeInTheDocument();
    });
  });
});
