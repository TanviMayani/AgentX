import { useEffect, useState } from "react";

const ACTIVE_STATUSES = new Set(["running", "planning"]);
const FINISHED_STATUSES = new Set([
  "completed",
  "partial",
  "failed",
  "rejected",
  "expired",
  "cancelled",
]);
const STEP_ESTIMATE_SECONDS = 20;

function formatRemaining(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 0) return "almost done";
  if (seconds < 60) return "under 1 min left";
  const totalMinutes = Math.ceil(seconds / 60);
  if (totalMinutes < 60) return `~${totalMinutes} min left`;
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  return minutes > 0 ? `~${hours}h ${minutes}m left` : `~${hours}h left`;
}

export default function TaskProgress({ task, compact = false }) {
  const [now, setNow] = useState(() => Date.now());
  const status = task?.status || "pending";
  const isActive = ACTIVE_STATUSES.has(status);
  const isFinished = FINISHED_STATUSES.has(status);
  const steps = Array.isArray(task?.plan) ? task.plan : [];
  const total = steps.length;
  const completed = steps.filter((s) => s.status === "completed").length;
  const failed = steps.filter((s) => s.status === "failed").length;
  const resolved = completed + failed;
  const activeStep =
    steps.find((s) => s.status === "in_progress") ||
    steps.find((s) => s.status === "approval_required") ||
    steps.find((s) => s.status === "pending");
  const currentStep =
    activeStep?.step_number || Math.min(resolved + 1, total || 1);

  useEffect(() => {
    if (!isActive) return undefined;
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [isActive]);

  if (!task) return null;

  let percent = total > 0 ? Math.round((resolved / total) * 100) : 0;
  if (status === "completed") percent = 100;
  percent = Math.max(0, Math.min(100, percent));

  let etaText = "";
  if (isActive && total > 0) {
    const startedMs = task.updated_at ? new Date(task.updated_at).getTime() : NaN;
    const elapsedSec = Number.isFinite(startedMs)
      ? Math.max(0, (now - startedMs) / 1000)
      : 0;
    let remainingSec;
    if (resolved > 0 && elapsedSec > 0) {
      remainingSec = (elapsedSec / resolved) * (total - resolved);
    } else {
      remainingSec = Math.max(10, total * STEP_ESTIMATE_SECONDS - elapsedSec);
    }
    etaText = formatRemaining(remainingSec);
  }

  const stepText =
    total > 0
      ? isFinished
        ? `${completed}/${total} steps`
        : `Step ${currentStep} of ${total}`
      : isActive
        ? "Preparing plan..."
        : "No steps";

  return (
    <div
      className={`task-progress ${compact ? "task-progress-compact" : ""}`}
      title={isActive ? `${stepText}${etaText ? ` · ${etaText}` : ""}` : stepText}
    >
      <div className="task-progress-head">
        <span className="task-progress-label">{stepText}</span>
        {isActive && etaText && (
          <span className="task-progress-eta">{etaText}</span>
        )}
        {isFinished && compact && (
          <span className="task-progress-eta">{percent}%</span>
        )}
      </div>
      <div
        className="task-progress-track"
        role="progressbar"
        aria-label="Task progress"
        aria-valuemin="0"
        aria-valuemax="100"
        aria-valuenow={percent}
      >
        <span
          className={`task-progress-fill task-progress-${status} ${
            isActive ? "is-active" : ""
          }`}
          style={{ width: `${percent}%` }}
        />
      </div>
    </div>
  );
}
