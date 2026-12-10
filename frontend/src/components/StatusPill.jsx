const LABELS = {
  completed: "Completed",
  approved: "Approved",
  connected: "Connected",
  sent: "Sent (Accepted by Gmail)",
  planned: "Planned",
  running: "Running",
  planning: "Planning",
  sending: "Sending",
  draft: "Draft",
  pending: "Pending",
  partial: "Partial",
  approval_required: "Approval Required",
  model_missing: "Model Missing",
  failed: "Failed",
  rejected: "Rejected",
  discarded: "Discarded",
  revoked: "Revoked",
  disconnected: "Disconnected",
  expired: "Expired",
  unreachable: "Unreachable",
};

export default function StatusPill({ status }) {
  const normalized = (status || "pending").toLowerCase();
  const label = LABELS[normalized] || status;
  return (
    <span className={`status-pill status-${normalized}`}>{label}</span>
  );
}
