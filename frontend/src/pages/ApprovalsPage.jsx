import { useState } from "react";
import { approvalsApi, extractApiError } from "../api/client.js";
import ExecutionTimeline from "../components/ExecutionTimeline.jsx";
import InlineEmailApproval from "../components/InlineEmailApproval.jsx";
import ResultText from "../components/ResultText.jsx";
import StatusPill from "../components/StatusPill.jsx";
import { RefreshIcon } from "../components/Icons.jsx";

export default function ApprovalsPage({
  approvals,
  emails = [],
  gmailStatus,
  onConnectGmail,
  loading,
  onRefresh,
  onDataChanged,
}) {
  const pendingEmailDrafts = emails.filter(
    (d) =>
      (d.status === "draft" || d.status === "approved") &&
      (d.task_id != null || Boolean(d.recipient_email?.trim()))
  );
  const [selectedApproval, setSelectedApproval] = useState(null);
  const [reasonById, setReasonById] = useState({});
  const [decidingId, setDecidingId] = useState(null);
  const [lastOutcome, setLastOutcome] = useState(null);
  const [error, setError] = useState("");
  const [feedback, setFeedback] = useState("");

  const handleInspect = async (approvalId) => {
    setError("");
    try {
      const detail = await approvalsApi.get(approvalId);
      setSelectedApproval(detail);
    } catch (err) {
      setError(extractApiError(err, "Could not load approval details."));
    }
  };

  const handleDecision = async (approvalId, action) => {
    if (decidingId) return;
    setError("");
    setFeedback("");
    setDecidingId(approvalId);
    const reason = (reasonById[approvalId] || "").trim();

    try {
      const result =
        action === "approve"
          ? await approvalsApi.approve(approvalId, reason)
          : await approvalsApi.reject(approvalId, reason);

      setLastOutcome(result);
      setSelectedApproval(result.approval);
      setFeedback(
        `Approval #${result.approval.id} (${result.approval.action_name}) was ${result.approval.status}. Task #${result.execution.task_id} status: ${result.execution.status}.`
      );
      if (onDataChanged) {
        await onDataChanged();
      }
    } catch (err) {
      setError(
        extractApiError(err, `Failed to ${action} approval #${approvalId}.`)
      );
      if (onRefresh) await onRefresh();
    } finally {
      setDecidingId(null);
    }
  };

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">Approvals</h1>
          <p className="page-subtitle">
            Review and authorize paused sensitive AgentX actions before execution continues.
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

      {error && (
        <div className="alert alert-error" role="alert">
          {error}
        </div>
      )}

      {feedback && (
        <div className="alert alert-info" role="status">
          {feedback}
        </div>
      )}

      {pendingEmailDrafts.length > 0 && (
        <section className="panel">
          <InlineEmailApproval
            drafts={pendingEmailDrafts}
            gmailStatus={gmailStatus}
            onConnectGmail={onConnectGmail}
            onDraftUpdated={onDataChanged}
            title="Pending Email Approvals"
          />
        </section>
      )}

      {(approvals.length > 0 || pendingEmailDrafts.length === 0) && (
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">
              Pending Browser Action Approvals ({approvals.length})
            </h2>
          </div>

          {approvals.length === 0 ? (
            <p className="empty-text">
              No pending browser or email actions require your approval right now.
            </p>
          ) : (
          <div className="approval-list">
            {approvals.map((item) => (
              <div key={item.id} className="approval-card">
                <div className="approval-card-top">
                  <div className="approval-badges">
                    <StatusPill status={item.status} />
                    <span className="task-ref">
                      Task #{item.task_id} · Approval #{item.id}
                    </span>
                  </div>
                  <button
                    type="button"
                    className="link-button"
                    onClick={() => handleInspect(item.id)}
                  >
                    Inspect Details
                  </button>
                </div>

                <h3 className="approval-action">{item.action_name}</h3>
                <p className="approval-desc">{item.action_description}</p>

                <div className="approval-times">
                  <span>
                    Requested: {new Date(item.requested_at).toLocaleString()}
                  </span>
                  <span>
                    Expires: {new Date(item.expires_at).toLocaleString()}
                  </span>
                </div>

                <pre className="approval-args">
                  {JSON.stringify(item.action_arguments || {}, null, 2)}
                </pre>

                {item.status === "pending" && (
                  <div className="approval-controls">
                    <input
                      type="text"
                      className="form-input"
                      placeholder="Optional decision note..."
                      value={reasonById[item.id] || ""}
                      onChange={(e) =>
                        setReasonById((prev) => ({
                          ...prev,
                          [item.id]: e.target.value,
                        }))
                      }
                      disabled={decidingId === item.id}
                    />
                    <div className="approval-buttons">
                      <button
                        type="button"
                        className="approve-button"
                        disabled={decidingId === item.id}
                        onClick={() => handleDecision(item.id, "approve")}
                      >
                        {decidingId === item.id ? "Processing..." : "Approve"}
                      </button>
                      <button
                        type="button"
                        className="reject-button"
                        disabled={decidingId === item.id}
                        onClick={() => handleDecision(item.id, "reject")}
                      >
                        Reject
                      </button>
                    </div>
                  </div>
                )}
              </div>
            ))}
          </div>
        )}
        </section>
      )}

      {(selectedApproval || lastOutcome) && (
        <div className="two-col-grid">
          {selectedApproval && (
            <section className="panel">
              <div className="panel-header">
                <h2 className="panel-title">
                  Approval #{selectedApproval.id} Details
                </h2>
                <StatusPill status={selectedApproval.status} />
              </div>
              <dl className="kv-list">
                <div className="kv-row">
                  <dt>Action</dt>
                  <dd>{selectedApproval.action_name}</dd>
                </div>
                <div className="kv-row">
                  <dt>Task ID</dt>
                  <dd>#{selectedApproval.task_id}</dd>
                </div>
                <div className="kv-row">
                  <dt>Description</dt>
                  <dd>{selectedApproval.action_description}</dd>
                </div>
                <div className="kv-row">
                  <dt>Requested At</dt>
                  <dd>
                    {new Date(selectedApproval.requested_at).toLocaleString()}
                  </dd>
                </div>
                <div className="kv-row">
                  <dt>Expires At</dt>
                  <dd>
                    {new Date(selectedApproval.expires_at).toLocaleString()}
                  </dd>
                </div>
                {selectedApproval.decided_at && (
                  <div className="kv-row">
                    <dt>Decided At</dt>
                    <dd>
                      {new Date(selectedApproval.decided_at).toLocaleString()}
                    </dd>
                  </div>
                )}
                {selectedApproval.decision_reason && (
                  <div className="kv-row">
                    <dt>Decision Reason</dt>
                    <dd>{selectedApproval.decision_reason}</dd>
                  </div>
                )}
              </dl>
            </section>
          )}

          {lastOutcome?.execution && (
            <section className="panel">
              <div className="panel-header">
                <h2 className="panel-title">
                  Resumed Task #{lastOutcome.execution.task_id}
                </h2>
                <StatusPill status={lastOutcome.execution.status} />
              </div>
              <ResultText text={lastOutcome.execution.final_answer} />
              <ExecutionTimeline execution={lastOutcome.execution} />
            </section>
          )}
        </div>
      )}
    </div>
  );
}
