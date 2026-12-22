const FINISHED_STATUS_LABELS = {
  completed: "Completed",
  partial: "Finished partially",
  failed: "Failed",
  rejected: "Rejected",
  expired: "Expired",
  approval_required: "Needs approval",
};

export function ensureNotificationPermission() {
  if (typeof window === "undefined" || !("Notification" in window)) return;
  if (Notification.permission !== "default") return;
  try {
    const result = Notification.requestPermission();
    if (result && typeof result.catch === "function") {
      result.catch(() => {});
    }
  } catch {
    // Ignore browsers that block permission requests.
  }
}

export function notifyTaskFinished(task) {
  if (!task || typeof window === "undefined" || !("Notification" in window)) return;
  if (Notification.permission !== "granted") return;

  const label = FINISHED_STATUS_LABELS[task.status] || task.status;
  const title = `AgentX: Task #${task.id} ${label}`;
  const description = String(task.task_description || "").trim();
  const body = description.length > 140 ? `${description.slice(0, 137)}...` : description;

  try {
    new Notification(title, {
      body: body || `Task #${task.id} is ${label.toLowerCase()}.`,
      icon: "/favicon.svg",
      tag: `agentx-task-${task.id}`,
    });
  } catch {
    // Ignore notification errors.
  }
}
