import StatusPill from "./StatusPill.jsx";
import { formatStepResult } from "../utils/formatStepResult.js";

function formatTimestamp(ts) {
  if (!ts) return "";
  try {
    return new Date(ts).toLocaleString();
  } catch {
    return String(ts);
  }
}

function classifyStepStage(step) {
  const desc = (step.description || "").toLowerCase();
  if (desc.startsWith("search web")) return "Web search";
  if (desc.startsWith("navigate to ")) return "Browser navigation";
  if (desc.startsWith("run browser_snapshot")) return "Browser observation";
  if (desc.startsWith("run browser_click") || desc.startsWith("run browser_type") || desc.startsWith("run browser_select_option")) return "Browser interaction";
  if (desc.startsWith("run browser_")) return "Browser observation";
  if (desc.includes("email draft")) return "Email drafts";
  if (desc.includes("awaiting human approval")) return "Approval requested";
  if (desc.includes("human approval")) return "Approval decision";
  if (desc.includes("excel report")) return "Excel report";
  if (desc.includes("finalize") || desc.includes("verify")) return "Verification";
  if (step.status === "pending") return "Planned step";
  return "Execution step";
}

export default function ExecutionTimeline({
  task,
  execution,
  steps = [],
}) {
  const activeTask = task || execution;
  const displaySteps = execution?.steps?.length ? execution.steps : steps;
  const taskStatus = execution?.status || task?.status || "pending";
  const createdAt = task?.created_at;
  const updatedAt = execution?.updated_at || task?.updated_at;

  if (!activeTask && displaySteps.length === 0) {
    return (
      <p className="empty-text">
        No execution events recorded yet. Submit or execute a task to view its timeline.
      </p>
    );
  }

  const events = [];

  if (activeTask) {
    events.push({
      id: "received",
      stage: "Task received",
      title: execution?.task_description || task?.task_description || "Task submitted",
      status: "completed",
      detail: createdAt ? `Saved at ${formatTimestamp(createdAt)}` : "Recorded in PostgreSQL",
      timestamp: createdAt,
    });

    events.push({
      id: "planning",
      stage: "Planning",
      title:
        taskStatus === "planning"
          ? "LangGraph + Qwen 2.5 7B is generating a structured plan"
          : "LangGraph + Qwen 2.5 7B structured plan ready",
      status: taskStatus === "planning" ? "running" : "completed",
      detail:
        displaySteps.length > 0
          ? `${displaySteps.length} step(s) saved in PostgreSQL`
          : "Task queued",
    });
  }

  for (const step of displaySteps) {
    events.push({
      id: `step-${step.id || step.step_number}`,
      stage: classifyStepStage(step),
      title: `Step ${step.step_number}: ${step.description}`,
      status: step.status,
      detail: (() => {
        const formatted = formatStepResult(step.result) ||
          (step.status === "pending" ? "Waiting to execute" : "");
        return formatted.length > 300 ? formatted.slice(0, 300).trim() + "…" : formatted;
      })(),
      timestamp: step.created_at,
    });
  }

  if (execution?.pending_approval) {
    const alreadyHasAwait = displaySteps.some((s) =>
      (s.description || "").toLowerCase().includes("awaiting human approval")
    );
    if (!alreadyHasAwait) {
      events.push({
        id: `approval-${execution.pending_approval.id}`,
        stage: "Approval requested",
        title: `Action: ${execution.pending_approval.action_name}`,
        status: execution.pending_approval.status,
        detail: execution.pending_approval.action_description,
        timestamp: execution.pending_approval.requested_at,
      });
    }
  }

  const isFinished = ["completed", "partial", "failed", "rejected", "expired", "cancelled"].includes(
    taskStatus
  );

  if (execution?.replan_history?.length > 0) {
    for (const rp of execution.replan_history) {
      events.push({
        id: `replan-${rp.attempt}`,
        stage: "Adaptive replanning",
        title: `Plan revised (Attempt #${rp.attempt})`,
        status: isFinished ? "completed" : "running",
        detail: rp.reason,
      });
    }
  }

  if (execution?.recovery_events?.length > 0) {
    for (const [idx, ev] of execution.recovery_events.entries()) {
      events.push({
        id: `recovery-${idx}`,
        stage: "Error recovery",
        title: ev.url || "Recovery",
        status: isFinished
          ? taskStatus === "failed" || taskStatus === "rejected"
            ? "failed"
            : "completed"
          : "pending",
        detail: `${ev.error} -> ${ev.recovery}`,
      });
    }
  }

  if (execution?.verification_reason) {
    const checks = execution.verification_checks || {};
    const verificationPassed =
      taskStatus === "completed" ||
      taskStatus === "partial" ||
      Boolean(execution.verified);
    events.push({
      id: "verification-audit",
      stage: "Verification",
      title:
        taskStatus === "completed"
          ? "Results verified against task objective"
          : taskStatus === "partial"
            ? "Partial completion verified"
            : verificationPassed
              ? "Results verified against task objective"
              : "Verification audit",
      status:
        taskStatus === "completed"
          ? "completed"
          : taskStatus === "partial"
            ? "partial"
            : verificationPassed
              ? "completed"
              : "failed",
      detail: checks.excel_requested
        ? `${execution.verification_reason} (Excel readable: ${
            checks.excel_reopened_and_readable ? "Yes" : "No"
          })`
        : execution.verification_reason,
    });
  }

  if (
    execution &&
    ["completed", "partial", "failed", "rejected", "expired"].includes(taskStatus)
  ) {
    events.push({
      id: "final-result",
      stage: "Final result",
      title:
        taskStatus === "completed"
          ? "Task completed and verified"
          : taskStatus === "partial"
            ? "Task finished with partial completion"
            : `Task finished with status: ${taskStatus}`,
      status: taskStatus,
      detail: execution.final_answer || execution.approval_reason || "",
      timestamp: updatedAt,
    });
  }

  return (
    <ol className="timeline">
      {events.map((item) => (
        <li key={item.id} className={`timeline-item timeline-${item.status}`}>
          <span className="timeline-dot" aria-hidden="true" />
          <div className="timeline-body">
            <div className="timeline-header">
              <span className="timeline-stage">{item.stage}</span>
              <StatusPill status={item.status} />
            </div>
            <p className="timeline-title">{item.title}</p>
            {item.detail && <p className="timeline-detail">{item.detail}</p>}
            {item.timestamp && (
              <span className="timeline-time">
                {formatTimestamp(item.timestamp)}
              </span>
            )}
          </div>
        </li>
      ))}
    </ol>
  );
}
