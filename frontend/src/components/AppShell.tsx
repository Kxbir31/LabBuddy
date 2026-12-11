import React, { useEffect, useState } from "react";
import {
  Activity,
  ClipboardCheck,
  FileSpreadsheet,
  LayoutDashboard,
  LogOut,
  Menu,
  MessageSquare,
  Settings,
  ShieldCheck,
  Sparkles,
  UploadCloud,
  X,
} from "lucide-react";
import type { UserPublic } from "../types/api";

export type NavRoute =
  | "dashboard"
  | "upload"
  | "reports"
  | "review"
  | "explanations"
  | "analytics"
  | "chat"
  | "privacy"
  | "settings";

interface NavItem {
  id: NavRoute;
  label: string;
  Icon: typeof LayoutDashboard;
}

const NAV_GROUPS: Array<{ title: string; items: NavItem[] }> = [
  {
    title: "Overview",
    items: [{ id: "dashboard", label: "Dashboard", Icon: LayoutDashboard }],
  },
  {
    title: "Laboratory",
    items: [
      { id: "upload", label: "Upload Report", Icon: UploadCloud },
      { id: "reports", label: "Lab Reports", Icon: FileSpreadsheet },
      { id: "review", label: "Review Queue", Icon: ClipboardCheck },
      { id: "explanations", label: "AI Explanations", Icon: Sparkles },
      { id: "analytics", label: "History & Trends", Icon: Activity },
      { id: "chat", label: "Ask LabBuddy", Icon: MessageSquare },
    ],
  },
  {
    title: "Account",
    items: [
      { id: "privacy", label: "Privacy & Ethics", Icon: ShieldCheck },
      { id: "settings", label: "Settings", Icon: Settings },
    ],
  },
];

interface AppShellProps {
  activeRoute: NavRoute;
  onNavigate: (route: NavRoute) => void;
  user: UserPublic;
  onLogout: () => void;
  banner?: { message: string; type: "success" | "error" | "info" } | null;
  onDismissBanner?: () => void;
  children: React.ReactNode;
}

function SidebarContent({
  activeRoute,
  onNavigate,
  user,
  onLogout,
  onCloseMobile,
}: {
  activeRoute: NavRoute;
  onNavigate: (route: NavRoute) => void;
  user: UserPublic;
  onLogout: () => void;
  onCloseMobile?: () => void;
}) {
  return (
    <div className="flex flex-col h-full bg-[var(--bg-card)] border-r border-[var(--border-subtle)] select-none">
      {/* Logo */}
      <div className="px-5 pt-6 pb-4 border-b border-[var(--border-subtle)] flex items-center justify-between">
        <div>
          <div className="flex items-center gap-2">
            <span
              className="w-2.5 h-2.5 rounded-full bg-[var(--accent-primary)] inline-block"
              aria-hidden="true"
            />
            <span className="font-display text-xl font-medium text-[var(--text-primary)] tracking-tight">
              LabBuddy
            </span>
          </div>
          <p className="text-[11px] text-[var(--text-secondary)] mt-0.5 mb-0">
            Longitudinal Lab Companion
          </p>
        </div>
        {onCloseMobile ? (
          <button
            type="button"
            onClick={onCloseMobile}
            aria-label="Close navigation menu"
            className="p-1.5 rounded-lg text-[var(--text-secondary)] hover:bg-[var(--bg-alt)] cursor-pointer md:hidden"
          >
            <X className="w-5 h-5" />
          </button>
        ) : null}
      </div>

      {/* Main Navigation */}
      <nav
        className="flex-1 overflow-y-auto px-3 py-4 space-y-5"
        aria-label="Primary navigation"
      >
        {NAV_GROUPS.map((group) => (
          <div key={group.title}>
            <div className="px-3 mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-[var(--text-secondary)]">
              {group.title}
            </div>
            <ul className="space-y-1 list-none p-0 m-0">
              {group.items.map(({ id, label, Icon }) => {
                const isActive = activeRoute === id;
                return (
                  <li key={id}>
                    <button
                      type="button"
                      data-nav-route={id}
                      aria-current={isActive ? "page" : undefined}
                      onClick={() => {
                        onNavigate(id);
                        onCloseMobile?.();
                      }}
                      className={`w-full flex items-center gap-3 px-3 py-2.5 rounded-xl text-sm transition-colors duration-150 cursor-pointer text-left ${
                        isActive
                          ? "bg-[var(--accent-surface)] text-[var(--accent-text)] font-semibold border border-[#CFD9CA]"
                          : "text-[var(--text-secondary)] hover:bg-[var(--bg-alt)] hover:text-[var(--text-primary)] border border-transparent"
                      }`}
                    >
                      <Icon className="w-4 h-4 shrink-0" strokeWidth={1.8} aria-hidden="true" />
                      <span>{label}</span>
                    </button>
                  </li>
                );
              })}
            </ul>
          </div>
        ))}
      </nav>

      {/* Account Footer */}
      <div className="p-4 border-t border-[var(--border-subtle)] bg-[var(--bg-page)]/60">
        <div className="mb-3 px-1">
          <div className="text-xs font-semibold text-[var(--text-primary)] truncate">
            {user.full_name}
          </div>
          <div className="text-[11px] text-[var(--text-secondary)] truncate">
            {user.email}
          </div>
        </div>
        <button
          type="button"
          onClick={onLogout}
          className="w-full flex items-center justify-center gap-2 px-3 py-2 rounded-xl text-xs font-medium bg-[var(--bg-alt)] text-[var(--text-primary)] hover:bg-[#EAE3D8] border border-[var(--border-subtle)] transition-colors cursor-pointer"
        >
          <LogOut className="w-3.5 h-3.5" aria-hidden="true" />
          <span>Sign Out</span>
        </button>
      </div>
    </div>
  );
}

export function AppShell({
  activeRoute,
  onNavigate,
  user,
  onLogout,
  banner,
  onDismissBanner,
  children,
}: AppShellProps) {
  const [drawerOpen, setDrawerOpen] = useState(false);

  // Close mobile drawer on Escape key and lock background scroll while open.
  useEffect(() => {
    if (!drawerOpen) {
      document.body.style.overflow = "";
      return;
    }
    document.body.style.overflow = "hidden";
    const handleKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        setDrawerOpen(false);
      }
    };
    window.addEventListener("keydown", handleKey);
    return () => {
      document.body.style.overflow = "";
      window.removeEventListener("keydown", handleKey);
    };
  }, [drawerOpen]);

  return (
    <div className="min-h-screen min-h-dvh bg-[var(--bg-page)] text-[var(--text-primary)]">
      {/* Desktop Fixed Sidebar */}
      <aside
        aria-label="Desktop sidebar"
        className="hidden md:block fixed top-0 left-0 h-screen h-dvh w-[var(--sidebar-width)] z-30"
      >
        <SidebarContent
          activeRoute={activeRoute}
          onNavigate={onNavigate}
          user={user}
          onLogout={onLogout}
        />
      </aside>

      {/* Mobile Top Bar */}
      <header className="md:hidden sticky top-0 z-20 flex items-center justify-between px-4 py-3 bg-[var(--bg-card)]/95 backdrop-blur-xs border-b border-[var(--border-subtle)]">
        <div className="flex items-center gap-2">
          <span
            className="w-2.5 h-2.5 rounded-full bg-[var(--accent-primary)] inline-block"
            aria-hidden="true"
          />
          <span className="font-display text-lg font-medium text-[var(--text-primary)]">
            LabBuddy
          </span>
        </div>
        <button
          type="button"
          onClick={() => setDrawerOpen(true)}
          aria-label="Open navigation menu"
          aria-expanded={drawerOpen}
          className="p-2 rounded-xl bg-[var(--bg-alt)] border border-[var(--border-subtle)] text-[var(--text-primary)] cursor-pointer"
        >
          <Menu className="w-5 h-5" />
        </button>
      </header>

      {/* Mobile Drawer */}
      {drawerOpen ? (
        <div
          className="fixed inset-0 z-40 md:hidden flex"
          role="dialog"
          aria-modal="true"
          aria-label="Mobile navigation drawer"
        >
          <div
            className="fixed inset-0 bg-[#2B2824]/40"
            onClick={() => setDrawerOpen(false)}
            aria-hidden="true"
          />
          <div className="relative w-72 max-w-[85vw] h-full z-50">
            <SidebarContent
              activeRoute={activeRoute}
              onNavigate={onNavigate}
              user={user}
              onLogout={onLogout}
              onCloseMobile={() => setDrawerOpen(false)}
            />
          </div>
        </div>
      ) : null}

      {/* Main Content Area (owns vertical scrolling, offset by fixed sidebar width on desktop) */}
      <main className="md:pl-[var(--sidebar-width)] min-h-screen min-h-dvh">
        <div className="max-w-5xl mx-auto px-4 sm:px-6 lg:px-8 py-6 sm:py-8">
          {banner ? (
            <div
              role="status"
              className={`mb-5 rounded-xl px-4 py-3 text-sm flex items-center justify-between gap-3 border ${
                banner.type === "error"
                  ? "bg-[var(--status-abnormal-bg)] text-[var(--status-abnormal-text)] border-[#E3BFB7]"
                  : banner.type === "success"
                    ? "bg-[var(--status-normal-bg)] text-[var(--status-normal-text)] border-[#C5D8C9]"
                    : "bg-[var(--bg-alt)] text-[var(--text-primary)] border-[var(--border-subtle)]"
              }`}
            >
              <span>{banner.message}</span>
              {onDismissBanner ? (
                <button
                  type="button"
                  onClick={onDismissBanner}
                  aria-label="Dismiss message"
                  className="text-xs font-semibold underline cursor-pointer shrink-0"
                >
                  Dismiss
                </button>
              ) : null}
            </div>
          ) : null}

          {children}
        </div>
      </main>
    </div>
  );
}
