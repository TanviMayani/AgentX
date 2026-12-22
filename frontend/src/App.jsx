import { useCallback, useEffect, useRef, useState } from "react";
import { googleLogout } from "@react-oauth/google";
import {
  TOKEN_STORAGE_KEY,
  approvalsApi,
  authApi,
  conversationsApi,
  documentsApi,
  emailsApi,
  extractApiError,
  gmailApi,
  memoriesApi,
  reportsApi,
  systemApi,
  tasksApi,
} from "./api/client.js";
import AuthView from "./components/AuthView.jsx";
import { notifyTaskFinished } from "./utils/notifications.js";
import {
  ApprovalsIcon,
  AssistantIcon,
  DocumentsIcon,
  EmailIcon,
  LogoutIcon,
  MemoryIcon,
  MenuIcon,
  OverviewIcon,
  ReportsIcon,
  SettingsIcon,
  TasksIcon,
} from "./components/Icons.jsx";
import ApprovalsPage from "./pages/ApprovalsPage.jsx";
import AssistantPage from "./pages/AssistantPage.jsx";
import DocumentsPage from "./pages/DocumentsPage.jsx";
import EmailPage from "./pages/EmailPage.jsx";
import MemoryPage from "./pages/MemoryPage.jsx";
import OverviewPage from "./pages/OverviewPage.jsx";
import ReportsPage from "./pages/ReportsPage.jsx";
import SettingsPage from "./pages/SettingsPage.jsx";
import TasksPage from "./pages/TasksPage.jsx";

const NAV_ITEMS = [
  { id: "overview", label: "Overview", Icon: OverviewIcon },
  { id: "assistant", label: "AI Assistant", Icon: AssistantIcon },
  { id: "tasks", label: "My Tasks", Icon: TasksIcon },
  { id: "documents", label: "Documents", Icon: DocumentsIcon },
  { id: "email", label: "Email", Icon: EmailIcon },
  { id: "approvals", label: "Approvals", Icon: ApprovalsIcon },
  { id: "reports", label: "Reports", Icon: ReportsIcon },
  { id: "memory", label: "Memory", Icon: MemoryIcon },
  { id: "settings", label: "Settings", Icon: SettingsIcon },
];

export default function App() {
  const [user, setUser] = useState(null);
  const [checkingSession, setCheckingSession] = useState(true);
  const [authError, setAuthError] = useState("");

  const [activePage, setActivePage] = useState("overview");
  const [mobileNavOpen, setMobileNavOpen] = useState(false);

  const [tasks, setTasks] = useState([]);
  const [approvals, setApprovals] = useState([]);
  const [reports, setReports] = useState([]);
  const [conversations, setConversations] = useState([]);
  const [memories, setMemories] = useState([]);
  const [documents, setDocuments] = useState([]);
  const [gmailStatus, setGmailStatus] = useState(null);
  const [emails, setEmails] = useState([]);
  const [gmailOAuthNotice, setGmailOAuthNotice] = useState(null);
  const [systemStatus, setSystemStatus] = useState(null);
  const [selectedTaskId, setSelectedTaskId] = useState(null);

  const [loadingDashboard, setLoadingDashboard] = useState(false);
  const [dashboardError, setDashboardError] = useState("");
  const [approvalBanner, setApprovalBanner] = useState(null);
  const [workingTaskIds, setWorkingTaskIds] = useState([]);
  const refreshInFlightRef = useRef(false);
  const seenPendingKeysRef = useRef(new Set());
  const initialPendingBaselineRef = useRef(false);
  const workingTaskIdsRef = useRef(new Set());
  const taskStatusRef = useRef(new Map());

  // Restore existing JWT session on initial mount using GET /auth/me.
  useEffect(() => {
    const token = localStorage.getItem(TOKEN_STORAGE_KEY);
    if (!token) {
      setCheckingSession(false);
      return;
    }

    let cancelled = false;
    async function restoreSession() {
      try {
        const me = await authApi.getMe();
        if (!cancelled) {
          setUser(me);
        }
      } catch (err) {
        localStorage.removeItem(TOKEN_STORAGE_KEY);
        if (!cancelled) {
          setAuthError(extractApiError(err, "Session expired. Please sign in again."));
        }
      } finally {
        if (!cancelled) {
          setCheckingSession(false);
        }
      }
    }

    restoreSession();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const gmailParam = params.get("gmail");
    if (gmailParam === "connected") {
      setGmailOAuthNotice({
        type: "info",
        message: "Gmail account connected and verified.",
      });
      setActivePage("email");
      window.history.replaceState({}, document.title, window.location.pathname);
    } else if (gmailParam === "error") {
      setGmailOAuthNotice({
        type: "error",
        message: params.get("reason") || "Gmail authorization failed.",
      });
      setActivePage("email");
      window.history.replaceState({}, document.title, window.location.pathname);
    }
  }, []);

  const handleLogout = useCallback(() => {
    googleLogout();
    localStorage.removeItem(TOKEN_STORAGE_KEY);
    setUser(null);
    setTasks([]);
    setApprovals([]);
    setReports([]);
    setConversations([]);
    setMemories([]);
    setDocuments([]);
    setGmailStatus(null);
    setEmails([]);
    setGmailOAuthNotice(null);
    setSystemStatus(null);
    setSelectedTaskId(null);
    setDashboardError("");
    setApprovalBanner(null);
    seenPendingKeysRef.current = new Set();
    initialPendingBaselineRef.current = false;
    workingTaskIdsRef.current = new Set();
    taskStatusRef.current = new Map();
    setWorkingTaskIds([]);
    setActivePage("overview");
    setMobileNavOpen(false);
  }, []);

  const refreshDashboardData = useCallback(
    async ({ silent = false } = {}) => {
      const token = localStorage.getItem(TOKEN_STORAGE_KEY);
      if (!token || refreshInFlightRef.current) return;

      refreshInFlightRef.current = true;
      if (!silent) {
        setLoadingDashboard(true);
        setDashboardError("");
      }
      try {
        const [
          taskList,
          approvalList,
          reportList,
          sysStatus,
          conversationList,
          memoryList,
          docList,
          gmailSt,
          emailList,
        ] = await Promise.all([
          tasksApi.list(),
          approvalsApi.listPending(),
          reportsApi.listAll(),
          systemApi.getStatus(),
          conversationsApi.list(),
          memoriesApi.list(),
          documentsApi.list(),
          gmailApi.getStatus(),
          emailsApi.list(),
        ]);
        const safeTaskList = taskList || [];
        setTasks(safeTaskList);
        const working = workingTaskIdsRef.current;
        const prevStatuses = taskStatusRef.current;
        const existingIds = new Set(safeTaskList.map((t) => t.id));
        const justFinished = [];
        const finishedStatuses = [
          "completed",
          "partial",
          "failed",
          "rejected",
          "expired",
          "approval_required",
        ];
        for (const t of safeTaskList) {
          if (["running", "planning"].includes(t.status)) {
            working.add(t.id);
          }
          if (finishedStatuses.includes(t.status) && working.has(t.id)) {
            working.delete(t.id);
            justFinished.push(t);
          }
          prevStatuses.set(t.id, t.status);
        }
        for (const id of Array.from(working)) {
          if (!existingIds.has(id) && prevStatuses.has(id)) {
            working.delete(id);
            prevStatuses.delete(id);
          }
        }
        setWorkingTaskIds(Array.from(working));
        justFinished.forEach((t) => notifyTaskFinished(t));
        setApprovals(approvalList || []);
        setReports(reportList || []);
        setSystemStatus(sysStatus || null);
        setConversations(conversationList || []);
        setMemories(memoryList || []);
        setDocuments(docList || []);
        setGmailStatus(gmailSt || null);
        setEmails(emailList || []);

        setSelectedTaskId((prev) => {
          if (prev && (taskList || []).some((t) => t.id === prev)) {
            return prev;
          }
          return taskList?.length ? taskList[0].id : null;
        });

        const actionableEmails = (emailList || []).filter(
          (d) =>
            (d.status === "draft" || d.status === "approved") &&
            (d.task_id != null || Boolean(d.recipient_email?.trim()))
        );
        const activeKeys = [
          ...actionableEmails.map((d) => `email:${d.id}`),
          ...(approvalList || []).map((a) => `approval:${a.id}`),
        ];

        if (!initialPendingBaselineRef.current) {
          initialPendingBaselineRef.current = true;
          activeKeys.forEach((k) => seenPendingKeysRef.current.add(k));
          if (activeKeys.length > 0) {
            setApprovalBanner({
              emailCount: actionableEmails.length,
              actionCount: (approvalList || []).length,
              message:
                actionableEmails.length > 0
                  ? `${actionableEmails.length} email(s) waiting for your Approve & Send decision.`
                  : `${(approvalList || []).length} action(s) waiting for your approval.`,
            });
          }
        } else {
          const newKeys = activeKeys.filter(
            (k) => !seenPendingKeysRef.current.has(k)
          );
          activeKeys.forEach((k) => seenPendingKeysRef.current.add(k));
          if (newKeys.length > 0) {
            setApprovalBanner({
              emailCount: actionableEmails.length,
              actionCount: (approvalList || []).length,
              message:
                actionableEmails.length > 0
                  ? `New Gmail approval ready (${actionableEmails.length} email waiting) — review and click Approve & Send.`
                  : `New action approval requested (${(approvalList || []).length} pending).`,
            });
          } else if (activeKeys.length === 0) {
            setApprovalBanner(null);
          }
        }
      } catch (err) {
        if (err?.response?.status === 401) {
          setAuthError("Your session expired. Please sign in again.");
          handleLogout();
          return;
        }
        if (!silent) {
          setDashboardError(
            extractApiError(err, "Could not sync AgentX data from the backend.")
          );
        }
      } finally {
        refreshInFlightRef.current = false;
        if (!silent) {
          setLoadingDashboard(false);
        }
      }
    },
    [handleLogout]
  );

  useEffect(() => {
    if (!user) return;
    refreshDashboardData();

    const timer = window.setInterval(() => {
      if (!document.hidden) {
        refreshDashboardData({ silent: true });
      }
    }, 2500);

    const handleVisibility = () => {
      if (!document.hidden) {
        refreshDashboardData({ silent: true });
      }
    };
    document.addEventListener("visibilitychange", handleVisibility);

    return () => {
      window.clearInterval(timer);
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [user, refreshDashboardData]);

  useEffect(() => {
    if (!user) return undefined;
    const handleTaskStarted = (event) => {
      const taskId = event?.detail?.taskId;
      if (!taskId) return;
      workingTaskIdsRef.current.add(taskId);
      setWorkingTaskIds(Array.from(workingTaskIdsRef.current));
    };
    window.addEventListener("agentx:task-started", handleTaskStarted);
    return () => window.removeEventListener("agentx:task-started", handleTaskStarted);
  }, [user]);

  const handleAuthenticated = (responseData) => {
    const { access_token: accessToken, user: authenticatedUser } = responseData;
    localStorage.setItem(TOKEN_STORAGE_KEY, accessToken);
    setAuthError("");
    setUser(authenticatedUser);
  };

  const handleNavigate = (pageId) => {
    setActivePage(pageId);
    setMobileNavOpen(false);
  };

  const handleSelectTask = (taskId) => {
    setSelectedTaskId(taskId);
    setActivePage("tasks");
    setMobileNavOpen(false);
  };

  const handleDownloadReport = async (report) => {
    setDashboardError("");
    try {
      await reportsApi.download(report);
    } catch (err) {
      setDashboardError(
        extractApiError(err, "Could not download the Excel report.")
      );
    }
  };

  const handleConnectGmail = async () => {
    setDashboardError("");
    try {
      const res = await gmailApi.connect();
      if (res?.auth_url) {
        window.location.assign(res.auth_url);
      }
    } catch (err) {
      setDashboardError(
        extractApiError(err, "Could not start Gmail OAuth authorization.")
      );
    }
  };

  const pendingEmailCount = emails.filter(
    (d) =>
      (d.status === "draft" || d.status === "approved") &&
      (d.task_id != null || Boolean(d.recipient_email?.trim()))
  ).length;
  const totalPendingApprovals = approvals.length + pendingEmailCount;
  const activeRunningTasks = tasks.filter((t) =>
    ["running", "planning"].includes(t.status)
  );
  const workingIds = Array.from(
    new Set([...activeRunningTasks.map((t) => t.id), ...workingTaskIds])
  );

  const handleAddMemory = async (memoryText, category) => {
    const saved = await memoriesApi.create(memoryText, category);
    setMemories((prev) => {
      const exists = prev.some((item) => item.id === saved.id);
      return exists
        ? prev.map((item) => (item.id === saved.id ? saved : item))
        : [saved, ...prev];
    });
    return saved;
  };

  const handleUpdateMemory = async (memoryId, payload) => {
    const updated = await memoriesApi.update(memoryId, payload);
    setMemories((prev) =>
      prev.map((item) => (item.id === memoryId ? updated : item))
    );
    return updated;
  };

  const handleDeleteMemory = async (memoryId) => {
    await memoriesApi.remove(memoryId);
    setMemories((prev) => prev.filter((item) => item.id !== memoryId));
  };

  if (checkingSession) {
    return (
      <main className="auth-shell">
        <section className="auth-card status-box">
          <div className="brand-badge centered">
            <AssistantIcon size={22} />
          </div>
          <h1 className="auth-title">AgentX</h1>
          <p className="auth-subtitle">Checking your session...</p>
        </section>
      </main>
    );
  }

  if (!user) {
    return (
      <AuthView
        onAuthenticated={handleAuthenticated}
        externalError={authError}
      />
    );
  }

  return (
    <div className="app-shell">
      {mobileNavOpen && (
        <div
          className="sidebar-backdrop"
          onClick={() => setMobileNavOpen(false)}
          aria-hidden="true"
        />
      )}

      <aside className={`sidebar ${mobileNavOpen ? "sidebar-open" : ""}`}>
        <div className="sidebar-brand">
          <div className="brand-badge">
            <AssistantIcon size={20} />
          </div>
          <div>
            <span className="brand-name">AgentX</span>
            <p className="brand-tag">Autonomous Operator</p>
          </div>
        </div>

        <nav className="sidebar-nav" aria-label="AgentX Navigation">
          {NAV_ITEMS.map(({ id, label, Icon }) => {
            const isActive = activePage === id;
            const showBadge = id === "approvals" && totalPendingApprovals > 0;
            return (
              <button
                key={id}
                type="button"
                className={`nav-item ${isActive ? "nav-item-active" : ""}`}
                onClick={() => handleNavigate(id)}
              >
                <Icon size={18} />
                <span className="nav-label">{label}</span>
                {showBadge && (
                  <span className="nav-badge">{totalPendingApprovals}</span>
                )}
              </button>
            );
          })}
        </nav>

        <div className="sidebar-footer">
          <div className="user-chip">
            <div className="user-avatar">
              {(user.name || "U").charAt(0).toUpperCase()}
            </div>
            <div className="user-meta">
              <span className="user-name">{user.name}</span>
              <span className="user-email">{user.email}</span>
            </div>
          </div>

          <button
            type="button"
            className="logout-nav-btn"
            onClick={handleLogout}
          >
            <LogoutIcon size={16} />
            <span>Log out</span>
          </button>
        </div>
      </aside>

      <div className="main-area">
        <header className="topbar">
          <button
            type="button"
            className="mobile-menu-btn"
            onClick={() => setMobileNavOpen((prev) => !prev)}
            aria-label="Toggle navigation menu"
          >
            <MenuIcon size={20} />
          </button>

          <div className="topbar-status">
            <span className="dot-indicator" />
            <span>
              AI Model: <strong>{systemStatus?.ai_model || "Qwen 2.5 7B"}</strong>
            </span>
          </div>

          <div className="topbar-right">
            {workingIds.length > 0 && (
              <button
                type="button"
                className="live-pill live-pill-running"
                onClick={() => handleSelectTask(workingIds[0])}
                title="View live progress"
              >
                <span className="working-spinner" aria-hidden="true" />
                <span>
                  AgentX is working… Task #{workingIds[0]}
                  {workingIds.length > 1
                    ? ` (+${workingIds.length - 1})`
                    : ""}
                </span>
              </button>
            )}

            {totalPendingApprovals > 0 && (
              <button
                type="button"
                className="live-pill live-pill-approval"
                onClick={() => handleNavigate("approvals")}
                title="Open Approvals queue"
              >
                {pendingEmailCount > 0
                  ? `${pendingEmailCount} Email Approval${pendingEmailCount > 1 ? "s" : ""}`
                  : `${totalPendingApprovals} Pending Approval${totalPendingApprovals > 1 ? "s" : ""}`}
              </button>
            )}
          </div>
        </header>

        <main className="content-area">
          {approvalBanner && activePage !== "approvals" && (
            <div className="notify-banner" role="status">
              <span>{approvalBanner.message}</span>
              <div className="notify-banner-actions">
                <button
                  type="button"
                  className="primary-button"
                  onClick={() => handleNavigate("approvals")}
                >
                  Open Approvals
                </button>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => setApprovalBanner(null)}
                >
                  Dismiss
                </button>
              </div>
            </div>
          )}

          {dashboardError && (
            <div className="alert alert-error bottom-gap" role="alert">
              {dashboardError}
            </div>
          )}

          {activePage === "overview" && (
            <OverviewPage
              tasks={tasks}
              approvals={approvals}
              pendingEmailCount={pendingEmailCount}
              reports={reports}
              loading={loadingDashboard}
              onRefresh={refreshDashboardData}
              onNavigate={handleNavigate}
              onSelectTask={handleSelectTask}
              onDownloadReport={handleDownloadReport}
            />
          )}

          {activePage === "assistant" && (
            <AssistantPage
              conversations={conversations}
              gmailStatus={gmailStatus}
              onConnectGmail={handleConnectGmail}
              onDataChanged={refreshDashboardData}
              onNavigate={handleNavigate}
              onDownloadReport={handleDownloadReport}
            />
          )}

          {activePage === "memory" && (
            <MemoryPage
              memories={memories}
              loading={loadingDashboard}
              onAddMemory={handleAddMemory}
              onUpdateMemory={handleUpdateMemory}
              onDeleteMemory={handleDeleteMemory}
              onRefresh={refreshDashboardData}
            />
          )}

          {activePage === "documents" && (
            <DocumentsPage
              documents={documents}
              loading={loadingDashboard}
              onRefresh={refreshDashboardData}
              onDataChanged={refreshDashboardData}
              onDownloadReport={handleDownloadReport}
            />
          )}

          {activePage === "email" && (
            <EmailPage
              gmailStatus={gmailStatus}
              emails={emails}
              oauthNotice={gmailOAuthNotice}
              loading={loadingDashboard}
              onRefresh={refreshDashboardData}
              onDataChanged={refreshDashboardData}
            />
          )}

          {activePage === "tasks" && (
            <TasksPage
              tasks={tasks}
              selectedTaskId={selectedTaskId}
              gmailStatus={gmailStatus}
              workingTaskIds={workingIds}
              onConnectGmail={handleConnectGmail}
              onSelectTask={setSelectedTaskId}
              onDataChanged={refreshDashboardData}
              onNavigate={handleNavigate}
              onDownloadReport={handleDownloadReport}
            />
          )}

          {activePage === "approvals" && (
            <ApprovalsPage
              approvals={approvals}
              emails={emails}
              gmailStatus={gmailStatus}
              onConnectGmail={handleConnectGmail}
              loading={loadingDashboard}
              onRefresh={refreshDashboardData}
              onDataChanged={refreshDashboardData}
            />
          )}

          {activePage === "reports" && (
            <ReportsPage
              reports={reports}
              loading={loadingDashboard}
              onRefresh={refreshDashboardData}
              onDownloadReport={handleDownloadReport}
              onSelectTask={handleSelectTask}
            />
          )}

          {activePage === "settings" && (
            <SettingsPage
              user={user}
              systemStatus={systemStatus}
              loading={loadingDashboard}
              onRefresh={refreshDashboardData}
            />
          )}
        </main>
      </div>
    </div>
  );
}
