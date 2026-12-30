const FINISHED_STATUSES = new Set([
  "completed",
  "partial",
  "failed",
  "rejected",
  "expired",
  "cancelled",
]);

export default function TaskProgress({ task, compact = false }) {
  const status = task?.status || "pending";
  const isFinished = FINISHED_STATUSES.has(status);
  const steps = Array.isArray(task?.plan) ? task.plan : [];
  const total = steps.length;
  const completed = steps.filter(
    (s) => s.status === "completed" || s.status === "approved"
  ).length;
  const failed = steps.filter((s) => s.status === "failed").length;
  const resolved = completed + failed;

  if (!task) return null;

  // While a task runs, its final step count is not known yet. Show the real
  // number of steps done so far. At the end show completed/total.
  const percent = isFinished
    ? status === "completed"
      ? 100
      : total > 0
        ? Math.round((resolved / total) * 100)
        : 0
    : 100;

  let stepText;
  if (isFinished) {
    stepText = total > 0 ? `${completed}/${total} steps` : "No steps";
  } else if (status === "approval_required") {
    stepText = total > 0 ? `${completed} steps done · waiting approval` : "Waiting approval";
  } else if (status === "running" || status === "planning") {
    stepText = total > 0 ? `${completed} step${completed === 1 ? "" : "s"} done` : "Preparing plan...";
  } else {
    stepText = total > 0 ? `${completed}/${total} steps` : "No steps";
  }

  const isLive = !isFinished;

  return (
    <div
      className={`task-progress ${compact ? "task-progress-compact" : ""}`}
      title={stepText}
    >
      <div className="task-progress-head">
        <span className="task-progress-label">{stepText}</span>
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
            isLive ? "is-active" : ""
          }`}
          style={{ width: `${percent}%` }}
        />
      </div>
    </div>
  );
}
