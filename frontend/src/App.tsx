import { useEffect, useState } from "react";
import { MotionConfig } from "framer-motion";
import {
  apiFetch,
  clearStoredToken,
  getStoredToken,
  setOnUnauthorized,
} from "./api/client";
import { AppShell, type NavRoute } from "./components/AppShell";
import { LoadingState } from "./components/States";
import { AuthPage } from "./pages/AuthPage";
import { ChatPage } from "./pages/ChatPage";
import { DashboardPage } from "./pages/DashboardPage";
import { ExplanationsPage } from "./pages/ExplanationsPage";
import { HistoryTrendsPage } from "./pages/HistoryTrendsPage";
import { PrivacyEthicsPage } from "./pages/PrivacyEthicsPage";
import { ReportsPage } from "./pages/ReportsPage";
import { ReviewQueuePage } from "./pages/ReviewQueuePage";
import { SettingsPage } from "./pages/SettingsPage";
import { UploadPage } from "./pages/UploadPage";
import type { UserPublic } from "./types/api";

export function App() {
  const [user, setUser] = useState<UserPublic | null>(null);
  const [checkingAuth, setCheckingAuth] = useState(true);
  const [route, setRoute] = useState<NavRoute>("dashboard");
  const [selectedReportId, setSelectedReportId] = useState<number | null>(null);
  const [selectedTestId, setSelectedTestId] = useState<string | null>(null);
  const [banner, setBanner] = useState<{
    message: string;
    type: "success" | "error" | "info";
  } | null>(null);

  useEffect(() => {
    setOnUnauthorized(() => {
      setUser(null);
      setRoute("dashboard");
    });
    return () => setOnUnauthorized(null);
  }, []);

  useEffect(() => {
    let active = true;
    (async () => {
      const token = getStoredToken();
      if (!token) {
        if (active) setCheckingAuth(false);
        return;
      }
      try {
        const me = await apiFetch<UserPublic>("/api/v1/auth/me");
        if (active) setUser(me);
      } catch {
        clearStoredToken();
        if (active) setUser(null);
      } finally {
        if (active) setCheckingAuth(false);
      }
    })();
    return () => {
      active = false;
    };
  }, []);

  async function handleLogout() {
    try {
      await apiFetch("/api/v1/auth/logout", { method: "POST" });
    } catch {
      // Clear local session regardless.
    }
    clearStoredToken();
    setUser(null);
    setSelectedReportId(null);
    setSelectedTestId(null);
    setRoute("dashboard");
  }

  function navigate(nextRoute: NavRoute) {
    setBanner(null);
    setRoute(nextRoute);
  }

  if (checkingAuth) {
    return (
      <div className="min-h-screen bg-[var(--bg-page)] flex items-center justify-center p-6">
        <LoadingState message="Restoring LabBuddy session..." />
      </div>
    );
  }

  if (!user) {
    return (
      <MotionConfig reducedMotion="user">
        <AuthPage
          onAuthenticated={(u) => {
            setUser(u);
            setRoute("dashboard");
          }}
        />
      </MotionConfig>
    );
  }

  return (
    <MotionConfig reducedMotion="user">
      <AppShell
        activeRoute={route}
        onNavigate={navigate}
        user={user}
        onLogout={() => void handleLogout()}
        banner={banner}
        onDismissBanner={() => setBanner(null)}
      >
        {route === "dashboard" ? (
          <DashboardPage
            user={user}
            onNavigate={navigate}
            onSelectReport={(rid, targetRoute) => {
              setSelectedReportId(rid);
              navigate(targetRoute);
            }}
            onSelectTest={(tid) => {
              setSelectedTestId(tid);
              navigate("analytics");
            }}
          />
        ) : null}

        {route === "upload" ? (
          <UploadPage
            onUploaded={(rid, targetRoute) => {
              setSelectedReportId(rid);
              navigate(targetRoute);
            }}
          />
        ) : null}

        {route === "reports" ? (
          <ReportsPage
            selectedReportId={selectedReportId}
            onSelectReport={setSelectedReportId}
            onNavigate={navigate}
            onOpenExplanations={(rid) => {
              setSelectedReportId(rid);
              navigate("explanations");
            }}
          />
        ) : null}

        {route === "review" ? (
          <ReviewQueuePage
            selectedReportId={selectedReportId}
            onSelectReport={setSelectedReportId}
            onNavigate={navigate}
          />
        ) : null}

        {route === "explanations" ? (
          <ExplanationsPage
            selectedReportId={selectedReportId}
            onSelectReport={setSelectedReportId}
            onNavigate={navigate}
          />
        ) : null}

        {route === "analytics" ? (
          <HistoryTrendsPage
            selectedTestId={selectedTestId}
            onSelectTest={setSelectedTestId}
            onNavigate={navigate}
          />
        ) : null}

        {route === "chat" ? <ChatPage onNavigate={navigate} /> : null}

        {route === "privacy" ? (
          <PrivacyEthicsPage onNavigate={navigate} />
        ) : null}

        {route === "settings" ? (
          <SettingsPage
            user={user}
            onLogout={() => void handleLogout()}
            onDataReset={() => {
              setSelectedReportId(null);
              setSelectedTestId(null);
            }}
          />
        ) : null}
      </AppShell>
    </MotionConfig>
  );
}

export default App;
