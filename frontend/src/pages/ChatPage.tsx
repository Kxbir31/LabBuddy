import { FormEvent, useEffect, useRef, useState } from "react";
import { MessageSquarePlus, Send, Trash2 } from "lucide-react";
import { apiFetch } from "../api/client";
import type { NavRoute } from "../components/AppShell";
import { Button } from "../components/Button";
import { Card } from "../components/Card";
import { PageHeader } from "../components/PageHeader";
import { EmptyState, ErrorState, LoadingState, MedicalDisclaimer } from "../components/States";
import type {
  ChatMessageItem,
  ChatMessageResponseData,
  ChatSessionDetailData,
  ChatSessionSummary,
} from "../types/api";

interface ChatPageProps {
  onNavigate: (route: NavRoute) => void;
}

interface LocalTurnMeta {
  grounding_status?: string;
  limitations?: string[];
  tool_names?: string[];
}

export function ChatPage({ onNavigate }: ChatPageProps) {
  const [sessions, setSessions] = useState<ChatSessionSummary[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [messages, setMessages] = useState<ChatMessageItem[]>([]);
  const [metaByIndex, setMetaByIndex] = useState<Record<number, LocalTurnMeta>>({});
  const [input, setInput] = useState("");
  const [loadingSessions, setLoadingSessions] = useState(true);
  const [sending, setSending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const endRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages, sending]);

  async function loadSessions(selectId?: string | null) {
    setLoadingSessions(true);
    setError(null);
    try {
      const list = await apiFetch<ChatSessionSummary[]>("/api/v1/chat/sessions");
      setSessions(list);
      const target =
        selectId && list.some((s) => s.session_id === selectId)
          ? selectId
          : list[0]?.session_id ?? null;
      setActiveSessionId(target);
      if (target) {
        const detail = await apiFetch<ChatSessionDetailData>(`/api/v1/chat/sessions/${target}`);
        setMessages(detail.messages);
      } else {
        setMessages([]);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load chat sessions.");
    } finally {
      setLoadingSessions(false);
    }
  }

  useEffect(() => {
    void loadSessions();
  }, []);

  async function handleNewSession() {
    setError(null);
    try {
      const created = await apiFetch<ChatSessionSummary>("/api/v1/chat/sessions", {
        method: "POST",
      });
      setMetaByIndex({});
      await loadSessions(created.session_id);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to create conversation.");
    }
  }

  async function handleSelectSession(sessionId: string) {
    setActiveSessionId(sessionId);
    setMetaByIndex({});
    setError(null);
    try {
      const detail = await apiFetch<ChatSessionDetailData>(`/api/v1/chat/sessions/${sessionId}`);
      setMessages(detail.messages);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load conversation.");
    }
  }

  async function handleDeleteSession(sessionId: string) {
    setError(null);
    try {
      await apiFetch(`/api/v1/chat/sessions/${sessionId}`, { method: "DELETE" });
      await loadSessions(null);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to delete conversation.");
    }
  }

  async function handleSend(e: FormEvent) {
    e.preventDefault();
    const trimmed = input.trim();
    if (!trimmed || sending) return;

    setSending(true);
    setError(null);
    try {
      let sid = activeSessionId;
      if (!sid) {
        const created = await apiFetch<ChatSessionSummary>("/api/v1/chat/sessions", {
          method: "POST",
        });
        sid = created.session_id;
        setActiveSessionId(sid);
      }

      const optimisticUser: ChatMessageItem = {
        role: "user",
        content: trimmed,
        timestamp: new Date().toISOString(),
      };
      setMessages((prev) => [...prev, optimisticUser]);
      setInput("");

      const res = await apiFetch<ChatMessageResponseData>(
        `/api/v1/chat/sessions/${sid}/messages`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ message: trimmed }),
        }
      );

      const assistantMsg: ChatMessageItem = {
        role: "assistant",
        content: res.reply,
        timestamp: res.timestamp,
      };
      setMessages((prev) => {
        const next = [...prev, assistantMsg];
        setMetaByIndex((m) => ({
          ...m,
          [next.length - 1]: {
            grounding_status: res.grounding_status,
            limitations: res.limitations,
            tool_names: res.tool_provenance.map((t) => t.tool_name),
          },
        }));
        return next;
      });
      const updatedList = await apiFetch<ChatSessionSummary[]>("/api/v1/chat/sessions");
      setSessions(updatedList);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to send message.");
    } finally {
      setSending(false);
    }
  }

  return (
    <div className="space-y-6">
      <PageHeader
        title="Ask LabBuddy"
        subtitle="Ask questions about your historical laboratory reports. Answers are grounded in verified SQLite records."
        actions={
          <Button onClick={() => void handleNewSession()}>
            <MessageSquarePlus className="w-4 h-4 mr-1.5" />
            New Conversation
          </Button>
        }
      />

      {error ? <ErrorState message={error} /> : null}

      <div className="grid grid-cols-1 lg:grid-cols-4 gap-5">
        <Card className="lg:col-span-1 space-y-2 h-fit">
          <div className="text-xs font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
            Conversations
          </div>
          {loadingSessions ? (
            <LoadingState message="Loading..." />
          ) : sessions.length === 0 ? (
            <div className="text-xs text-[var(--text-secondary)] py-2">
              No conversations yet. Start one by asking a question.
            </div>
          ) : (
            <div className="space-y-1.5">
              {sessions.map((s) => (
                <div
                  key={s.session_id}
                  className={`flex items-center justify-between gap-2 p-2 rounded-lg border text-xs ${
                    s.session_id === activeSessionId
                      ? "bg-[var(--accent-surface)] border-[var(--accent-border)]"
                      : "bg-[var(--bg-page)] border-[var(--border-subtle)]"
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => void handleSelectSession(s.session_id)}
                    className="text-left flex-1 truncate font-medium text-[var(--text-primary)] bg-transparent border-0 p-0 cursor-pointer"
                  >
                    {s.preview || "New conversation"}
                  </button>
                  <button
                    type="button"
                    aria-label="Delete conversation"
                    onClick={() => void handleDeleteSession(s.session_id)}
                    className="text-[var(--text-secondary)] hover:text-[var(--status-high-text)] bg-transparent border-0 p-1 cursor-pointer"
                  >
                    <Trash2 className="w-3.5 h-3.5" />
                  </button>
                </div>
              ))}
            </div>
          )}
        </Card>

        <Card className="lg:col-span-3 flex flex-col min-h-[480px] max-h-[680px]">
          <div className="flex-1 overflow-y-auto space-y-3 pr-1">
            {messages.length === 0 ? (
              <EmptyState
                title="Ask about your lab history"
                description='Try "Show my hemoglobin trend", "Which parameters are currently abnormal?", or "Compare my last two cholesterol results."'
                action={
                  <Button variant="secondary" onClick={() => onNavigate("reports")}>
                    View Lab Reports
                  </Button>
                }
              />
            ) : (
              messages.map((msg, idx) => {
                const isUser = msg.role === "user";
                const meta = metaByIndex[idx];
                return (
                  <div
                    key={`${msg.timestamp}-${idx}`}
                    className={`flex flex-col ${isUser ? "items-end" : "items-start"}`}
                  >
                    <div
                      className={`max-w-[85%] rounded-xl px-4 py-2.5 text-sm whitespace-pre-wrap ${
                        isUser
                          ? "bg-[var(--accent-primary)] text-white"
                          : "bg-[var(--bg-page)] text-[var(--text-primary)] border border-[var(--border-subtle)]"
                      }`}
                    >
                      {msg.content}
                    </div>
                    {!isUser && meta && meta.grounding_status === "WARNING" ? (
                      <div
                        role="status"
                        className="text-[11px] font-medium text-[var(--status-borderline-text)] bg-[var(--status-borderline-bg)] border border-[#E6CE9E] rounded-md px-2 py-0.5 mt-1 max-w-[85%]"
                      >
                        Grounding notice: Response was adjusted to remain grounded in verified SQLite records.
                      </div>
                    ) : null}
                    {!isUser && meta && (meta.limitations?.length || meta.tool_names?.length) ? (
                      <div className="text-[11px] text-[var(--text-secondary)] mt-1 max-w-[85%]">
                        {meta.tool_names?.length ? `Sources: ${meta.tool_names.join(", ")}` : ""}
                        {meta.limitations?.length ? ` • Limitations: ${meta.limitations.join("; ")}` : ""}
                      </div>
                    ) : null}
                  </div>
                );
              })
            )}
            {sending ? (
              <div className="text-xs text-[var(--text-secondary)] italic">
                LabBuddy is querying your verified records...
              </div>
            ) : null}
            <div ref={endRef} />
          </div>

          <form onSubmit={(e) => void handleSend(e)} className="pt-4 mt-3 border-t border-[var(--border-subtle)] flex gap-2">
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Ask a question about your lab trends, latest results, or changes..."
              disabled={sending}
              className="flex-1 px-3 py-2 text-sm rounded-lg border border-[var(--border-subtle)] bg-[var(--bg-surface)] text-[var(--text-primary)]"
            />
            <Button type="submit" disabled={!input.trim() || sending}>
              <Send className="w-4 h-4 mr-1.5" />
              Send
            </Button>
          </form>
        </Card>
      </div>

      <MedicalDisclaimer />
    </div>
  );
}
