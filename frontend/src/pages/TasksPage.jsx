import { useEffect, useRef, useState } from "react";
import {
  extractApiError,
  reportsApi,
  tasksApi,
} from "../api/client.js";
import ExecutionTimeline from "../components/ExecutionTimeline.jsx";
import InlineEmailApproval from "../components/InlineEmailApproval.jsx";
import ResearchTelemetry from "../components/ResearchTelemetry.jsx";
import ResultText from "../components/ResultText.jsx";
import StatusPill from "../components/StatusPill.jsx";
import TaskProgress from "../components/TaskProgress.jsx";
import { ensureNotificationPermission } from "../utils/notifications.js";
import { DownloadIcon, PlayIcon, RefreshIcon, TrashIcon } from "../components/Icons.jsx";

export default function TasksPage({
  tasks,
  selectedTaskId,
  gmailStatus,
  workingTaskIds = [],
  onConnectGmail,
  onSelectTask,
  onDataChanged,
  onNavigate,
  onDownloadReport,
}) {
  const isTaskWorking = (task) =>
    workingTaskIds.includes(task.id) ||
    task.status === "running" ||
    task.status === "planning";
  const [detailTask, setDetailTask] = useState(null);
  const [detailExecution, setDetailExecution] = useState(null);
  const [detailReports, setDetailReports] = useState([]);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [actionBusy, setActionBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const detailRequestRef = useRef(0);
  const detailPanelRef = useRef(null);

  const loadTaskDetails = async (taskId, { silent = false } = {}) => {
    if (!taskId) {
      detailRequestRef.current += 1;
      setDetailTask(null);
      setDetailExecution(null);
      setDetailReports([]);
      return;
    }

    const requestId = detailRequestRef.current + 1;
    detailRequestRef.current = requestId;

    if (!silent) {
      setLoadingDetail(true);
      setError("");
    }
    try {
      const [taskData, execData, reportData] = await Promise.all([
        tasksApi.get(taskId),
        tasksApi.getExecution(taskId),
        reportsApi.listByTask(taskId),
      ]);
      // Ignore late responses from an older poll or a previously selected task.
      if (requestId !== detailRequestRef.current) return;
      setDetailTask(taskData);
      setDetailExecution(execData);
      setDetailReports(reportData || []);
    } catch (err) {
      if (requestId !== detailRequestRef.current) return;
      if (!silent) {
        setError(extractApiError(err, "Could not load task details."));
      }
    } finally {
      if (!silent && requestId === detailRequestRef.current) {
        setLoadingDetail(false);
      }
    }
  };

  useEffect(() => {
    setDetailTask(null);
    setDetailExecution(null);
    setDetailReports([]);
    if (selectedTaskId) {
      loadTaskDetails(selectedTaskId);
    } else {
      detailRequestRef.current += 1;
    }
  }, [selectedTaskId]);

  // Keep the open task synced with the server in real time, for every status.
  useEffect(() => {
    if (!selectedTaskId) return;

    const poll = () => {
      if (!document.hidden) {
        loadTaskDetails(selectedTaskId, { silent: true });
      }
    };

    const pollTimer = window.setInterval(poll, 2500);
    const handleVisibility = () => {
      if (!document.hidden) poll();
    };
    document.addEventListener("visibilitychange", handleVisibility);

    return () => {
      window.clearInterval(pollTimer);
      document.removeEventListener("visibilitychange", handleVisibility);
    };
  }, [selectedTaskId]);

  const handleViewDetails = (taskId) => {
    onSelectTask(taskId);
    if (window.matchMedia("(max-width: 1024px)").matches) {
      window.requestAnimationFrame(() => {
        detailPanelRef.current?.scrollIntoView({ block: "start" });
      });
    }
  };

  const handleExecuteTask = (taskId) => {
    if (actionBusy || workingTaskIds.includes(taskId)) return;
    setError("");
    setNotice("");
    ensureNotificationPermission();
    window.dispatchEvent(
      new CustomEvent("agentx:task-started", { detail: { taskId } })
    );
    setNotice(
      `Task #${taskId} is running in the background. You can leave this page and keep working.`
    );
    tasksApi
      .execute(taskId, 80, 30)
      .then(async () => {
        await loadTaskDetails(taskId, { silent: true });
        if (onDataChanged) await onDataChanged();
      })
      .catch((err) => {
        setError(extractApiError(err, "Failed to execute task."));
      });
  };

  const handleStopTask = async (taskId) => {
    if (actionBusy) return;
    setActionBusy(true);
    setError("");
    setNotice("");
    try {
      await tasksApi.stop(taskId);
      await loadTaskDetails(taskId);
      if (onDataChanged) await onDataChanged();
      setNotice(`Task #${taskId} was stopped.`);
    } catch (err) {
      setError(extractApiError(err, "Could not stop task."));
    } finally {
      setActionBusy(false);
    }
  };

  const handleDeleteTask = async (taskId) => {
    if (actionBusy) return;
    const ok = window.confirm(
      `Delete task #${taskId}? Its steps, approvals, reports, and saved checkpoints will be removed.`
    );
    if (!ok) return;
    setActionBusy(true);
    setError("");
    setNotice("");
    try {
      await tasksApi.remove(taskId);
      const remaining = tasks.filter((t) => t.id !== taskId);
      if (selectedTaskId === taskId) {
        onSelectTask(remaining[0]?.id ?? null);
      }
      if (onDataChanged) await onDataChanged();
      setNotice(`Task #${taskId} deleted.`);
    } catch (err) {
      setError(extractApiError(err, "Could not delete task."));
    } finally {
      setActionBusy(false);
    }
  };

  const handleGenerateExcel = async (taskId) => {
    if (actionBusy) return;
    setActionBusy(true);
    setError("");
    setNotice("");
    try {
      const createdReport = await reportsApi.generateForTask(taskId);
      await loadTaskDetails(taskId);
      if (onDataChanged) await onDataChanged();
      setNotice(`Generated report: ${createdReport.filename}`);
    } catch (err) {
      setError(extractApiError(err, "Could not generate Excel report."));
    } finally {
      setActionBusy(false);
    }
  };

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">My Tasks</h1>
          <p className="page-subtitle">
            Inspect your saved tasks, execution progress, timelines, and generated reports.
          </p>
        </div>
        <button
          type="button"
          className="secondary-button icon-button"
          onClick={onDataChanged}
        >
          <RefreshIcon size={16} />
          <span>Refresh</span>
        </button>
      </div>

      {error && (
        <div className="alert alert-error" role="alert">
          {error}
        </div>
      )}
      {notice && (
        <div className="alert alert-info" role="status">
          {notice}
        </div>
      )}

      {tasks.length === 0 ? (
        <section className="panel empty-box">
          <p className="empty-text">
            You have not created any AgentX tasks yet.
          </p>
          <button
            type="button"
            className="primary-button"
            onClick={() => onNavigate("assistant")}
          >
            Open AI Assistant
          </button>
        </section>
      ) : (
        <div className={`tasks-layout ${selectedTaskId ? "has-selection" : ""}`}>
          <section className="panel tasks-table-panel">
            <h2 className="panel-title">Tasks ({tasks.length})</h2>
            <div className="task-table-wrap">
              <table className="data-table tasks-table">
                <thead>
                  <tr>
                    <th>ID</th>
                    <th>Task &amp; Progress</th>
                    <th>Status</th>
                    <th>Action</th>
                  </tr>
                </thead>
                <tbody>
                  {tasks.map((task) => {
                    const isSelected = selectedTaskId === task.id;
                    return (
                      <tr
                        key={task.id}
                        className={isSelected ? "selected-row" : ""}
                      >
                        <td>#{task.id}</td>
                        <td className="desc-cell">
                          <span className="task-title-text">{task.task_description}</span>
                          <span className="task-row-date">
                            {new Date(task.created_at).toLocaleString()}
                          </span>
                          <div className="task-row-progress">
                            <TaskProgress task={task} compact />
                          </div>
                        </td>
                        <td>
                          <StatusPill status={task.status} />
                        </td>
                        <td>
                          <div className="action-row">
                            <button
                              type="button"
                              className="secondary-button"
                              onClick={() => handleViewDetails(task.id)}
                            >
                              Details
                            </button>
                            <button
                              type="button"
                              className="reject-button icon-button"
                              disabled={actionBusy}
                              title={`Delete task #${task.id}`}
                              aria-label={`Delete task #${task.id}`}
                              onClick={() => handleDeleteTask(task.id)}
                            >
                              <TrashIcon size={14} />
                            </button>
                          </div>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </section>

          <section className="panel tasks-detail-panel" ref={detailPanelRef}>
            {!selectedTaskId ? (
              <p className="empty-text">
                Select a task from the table to view its plan, execution timeline, and reports.
              </p>
            ) : loadingDetail ? (
              <p className="empty-text">Loading task #{selectedTaskId} details...</p>
            ) : detailTask ? (
              <div className="detail-stack">
                <div className="panel-header">
                  <div>
                    <h2 className="panel-title">Task #{detailTask.id}</h2>
                    <p className="item-meta">
                      Created {new Date(detailTask.created_at).toLocaleString()}
                    </p>
                  </div>
                  <StatusPill status={detailTask.status} />
                </div>

                <p className="task-quote">{detailTask.task_description}</p>

                <TaskProgress
                  task={{
                    ...detailTask,
                    plan: detailTask.plan?.length
                      ? detailTask.plan
                      : detailExecution?.steps || [],
                  }}
                />

                <div className="detail-actions">
                  {(detailTask.status === "running" ||
                    detailTask.status === "planning") && (
                    <button
                      type="button"
                      className="reject-button"
                      disabled={actionBusy}
                      onClick={() => handleStopTask(detailTask.id)}
                    >
                      {actionBusy ? "Stopping..." : "Stop Task"}
                    </button>
                  )}

                  {!isTaskWorking(detailTask) && (
                    <button
                      type="button"
                      className="primary-button icon-button"
                      disabled={actionBusy}
                      onClick={() => handleExecuteTask(detailTask.id)}
                    >
                      <PlayIcon size={15} />
                      <span>
                        {detailTask.status === "planned"
                          ? "Execute Task"
                          : "Re-run Task"}
                      </span>
                    </button>
                  )}

                  {isTaskWorking(detailTask) &&
                    detailTask.status !== "running" &&
                    detailTask.status !== "planning" && (
                      <button
                        type="button"
                        className="primary-button icon-button"
                        disabled
                      >
                        <span className="working-spinner" aria-hidden="true" />
                        <span>Starting in background...</span>
                      </button>
                    )}

                  {detailTask.status === "completed" && (
                    <button
                      type="button"
                      className="secondary-button"
                      disabled={actionBusy}
                      onClick={() => handleGenerateExcel(detailTask.id)}
                    >
                      Generate Excel Report
                    </button>
                  )}

                  {detailTask.status === "approval_required" && (
                    <button
                      type="button"
                      className="secondary-button"
                      onClick={() => onNavigate("approvals")}
                    >
                      Review Pending Approval
                    </button>
                  )}

                  {detailTask.status !== "running" && !isTaskWorking(detailTask) && (
                    <button
                      type="button"
                      className="reject-button icon-button"
                      disabled={actionBusy}
                      onClick={() => handleDeleteTask(detailTask.id)}
                    >
                      <TrashIcon size={14} />
                      <span>Delete Task</span>
                    </button>
                  )}
                </div>

                {detailExecution && (
                  <ResearchTelemetry
                    execution={{ ...detailExecution, status: detailTask.status }}
                  />
                )}

                {detailExecution?.final_answer && (
                  <div className="result-box">
                    <h3 className="sub-heading">Execution Result</h3>
                    <ResultText text={detailExecution.final_answer} />
                  </div>
                )}

                <InlineEmailApproval
                  drafts={detailExecution?.generated_email_drafts || []}
                  gmailStatus={gmailStatus}
                  onConnectGmail={onConnectGmail}
                  onDraftUpdated={async () => {
                    if (detailTask?.id) {
                      await loadTaskDetails(detailTask.id);
                    }
                    if (onDataChanged) await onDataChanged();
                  }}
                />

                <div>
                  <h3 className="sub-heading">Execution Timeline</h3>
                  <ExecutionTimeline
                    task={detailTask}
                    execution={{
                      ...detailExecution,
                      status: detailTask.status,
                    }}
                    steps={detailTask.plan || []}
                  />
                </div>

                <div>
                  <h3 className="sub-heading">
                    Related Reports ({detailReports.length})
                  </h3>
                  {detailReports.length === 0 ? (
                    <p className="empty-text">
                      No Excel reports generated for this task yet.
                    </p>
                  ) : (
                    <ul className="compact-list">
                      {detailReports.map((rep) => (
                        <li key={rep.id} className="compact-item">
                          <div className="compact-main">
                            <span className="item-title">{rep.filename}</span>
                            <span className="item-meta">
                              {rep.row_count} rows × {rep.column_count} cols ·{" "}
                              {new Date(rep.created_at).toLocaleString()}
                            </span>
                          </div>
                          <button
                            type="button"
                            className="secondary-button icon-button"
                            onClick={() => onDownloadReport(rep)}
                          >
                            <DownloadIcon size={15} />
                            <span>Download</span>
                          </button>
                        </li>
                      ))}
                    </ul>
                  )}
                </div>
              </div>
            ) : null}
          </section>
        </div>
      )}
    </div>
  );
}
