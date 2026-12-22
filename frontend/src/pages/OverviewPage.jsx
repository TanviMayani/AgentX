import StatusPill from "../components/StatusPill.jsx";
import TaskProgress from "../components/TaskProgress.jsx";
import {
  ApprovalsIcon,
  CheckIcon,
  ClockIcon,
  DownloadIcon,
  RefreshIcon,
  TasksIcon,
} from "../components/Icons.jsx";

export default function OverviewPage({
  tasks,
  approvals,
  pendingEmailCount = 0,
  reports,
  loading,
  onRefresh,
  onNavigate,
  onSelectTask,
  onDownloadReport,
}) {
  const totalTasks = tasks.length;
  const completedTasks = tasks.filter((t) => t.status === "completed").length;
  const runningTasks = tasks.filter((t) =>
    ["running", "planning"].includes(t.status)
  ).length;
  const totalPendingDecisions = approvals.length + pendingEmailCount;
  const awaitingApproval = Math.max(
    tasks.filter((t) => t.status === "approval_required").length,
    totalPendingDecisions
  );

  const recentTasks = tasks.slice(0, 5);
  const recentReports = reports.slice(0, 5);

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">Overview</h1>
          <p className="page-subtitle">
            Real-time summary of your AgentX tasks, approvals, and Excel reports.
          </p>
        </div>
        <button
          type="button"
          className="secondary-button icon-button"
          onClick={onRefresh}
          disabled={loading}
        >
          <RefreshIcon size={16} />
          <span>{loading ? "Refreshing..." : "Refresh"}</span>
        </button>
      </div>

      <section className="stats-grid">
        <div className="stat-card">
          <div className="stat-top">
            <span className="stat-label">Total Tasks</span>
            <TasksIcon size={18} className="stat-icon accent-blue" />
          </div>
          <p className="stat-value">{totalTasks}</p>
        </div>

        <div className="stat-card">
          <div className="stat-top">
            <span className="stat-label">Completed</span>
            <CheckIcon size={18} className="stat-icon accent-green" />
          </div>
          <p className="stat-value">{completedTasks}</p>
        </div>

        <div className="stat-card">
          <div className="stat-top">
            <span className="stat-label">Running</span>
            <ClockIcon size={18} className="stat-icon accent-cyan" />
          </div>
          <p className="stat-value">{runningTasks}</p>
        </div>

        <div className="stat-card">
          <div className="stat-top">
            <span className="stat-label">Awaiting Approval</span>
            <ApprovalsIcon size={18} className="stat-icon accent-amber" />
          </div>
          <p className="stat-value">{awaitingApproval}</p>
          {totalPendingDecisions > 0 && (
            <button
              type="button"
              className="inline-link-btn"
              onClick={() => onNavigate("approvals")}
            >
              Review {totalPendingDecisions} pending
            </button>
          )}
        </div>
      </section>

      <div className="two-col-grid">
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Recent Task Activity</h2>
            <button
              type="button"
              className="link-button"
              onClick={() => onNavigate("tasks")}
            >
              View all
            </button>
          </div>

          {recentTasks.length === 0 ? (
            <div className="empty-box">
              <p className="empty-text">No tasks yet.</p>
              <button
                type="button"
                className="primary-button"
                onClick={() => onNavigate("assistant")}
              >
                Create First Task
              </button>
            </div>
          ) : (
            <ul className="compact-list">
              {recentTasks.map((task) => (
                <li key={task.id} className="compact-item">
                  <div className="compact-main">
                    <button
                      type="button"
                      className="item-title-btn"
                      onClick={() => onSelectTask(task.id)}
                    >
                      #{task.id} · {task.task_description}
                    </button>
                    <span className="item-meta">
                      {new Date(task.created_at).toLocaleString()} ·{" "}
                      {task.plan?.length || 0} step(s)
                    </span>
                    <div className="overview-task-progress">
                      <TaskProgress task={task} compact />
                    </div>
                  </div>
                  <StatusPill status={task.status} />
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">Recently Generated Reports</h2>
            <button
              type="button"
              className="link-button"
              onClick={() => onNavigate("reports")}
            >
              View all
            </button>
          </div>

          {recentReports.length === 0 ? (
            <div className="empty-box">
              <p className="empty-text">
                No Excel reports generated yet. Ask AI Assistant to prepare an Excel report.
              </p>
            </div>
          ) : (
            <ul className="compact-list">
              {recentReports.map((report) => (
                <li key={report.id} className="compact-item">
                  <div className="compact-main">
                    <span className="item-title">{report.filename}</span>
                    <span className="item-meta">
                      Task #{report.task_id} · {report.row_count} rows ×{" "}
                      {report.column_count} cols
                    </span>
                  </div>
                  <button
                    type="button"
                    className="secondary-button icon-button"
                    onClick={() => onDownloadReport(report)}
                  >
                    <DownloadIcon size={15} />
                    <span>Download</span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </section>
      </div>
    </div>
  );
}
