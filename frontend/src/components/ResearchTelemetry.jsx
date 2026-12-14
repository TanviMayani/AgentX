import StatusPill from "./StatusPill.jsx";

export default function ResearchTelemetry({ execution }) {
  if (!execution) return null;

  const pagesVisited = execution.pages_visited || [];
  const searchResults = execution.search_results || [];
  const emailDrafts = execution.generated_email_drafts || [];
  const recoveryEvents = execution.recovery_events || [];
  const extractedRecords = execution.extracted_records || [];
  const completedSubtasks = execution.completed_subtasks || [];
  const pendingSubtasks = execution.pending_subtasks || [];
  const failedSubtasks = execution.failed_subtasks || [];
  const replanHistory = execution.replan_history || [];
  const checks = execution.verification_checks || {};

  return (
    <div className="telemetry-box">
      <div className="telemetry-header">
        <h3 className="sub-heading no-margin">Execution & Verification Telemetry</h3>
        <StatusPill status={execution.status} />
      </div>

      <div className="telemetry-grid">
        <div className="telemetry-card">
          <span className="telemetry-label">Current Action</span>
          <span className="telemetry-value">
            {execution.current_action || execution.current_url || "—"}
          </span>
        </div>

        <div className="telemetry-card">
          <span className="telemetry-label">Pages Visited</span>
          <span className="telemetry-value">
            {pagesVisited.length} / {execution.max_pages ?? 30}
          </span>
        </div>

        <div className="telemetry-card">
          <span className="telemetry-label">Records / Subtasks</span>
          <span className="telemetry-value">
            {execution.records_collected ?? extractedRecords.length} rec ·{" "}
            {completedSubtasks.length}/{completedSubtasks.length + pendingSubtasks.length + failedSubtasks.length} done
          </span>
        </div>

        <div className="telemetry-card">
          <span className="telemetry-label">Recoveries / Replans</span>
          <span className="telemetry-value">
            {recoveryEvents.length} err · {execution.replan_count ?? replanHistory.length} replan
          </span>
        </div>
      </div>

      {execution.current_subtask && (
        <div className="telemetry-subsection">
          <span className="telemetry-label">Active Subtask</span>
          <p className="telemetry-inline-note">{execution.current_subtask}</p>
        </div>
      )}

      {execution.verification_reason && (
        <div className="telemetry-subsection">
          <span className="telemetry-label">Verification Audit</span>
          <p className="telemetry-inline-note">
            {execution.verification_reason}
            {checks.excel_requested &&
              ` (Excel readable: ${checks.excel_reopened_and_readable ? "Yes" : "No"})`}
          </p>
        </div>
      )}

      {(completedSubtasks.length > 0 || failedSubtasks.length > 0 || pendingSubtasks.length > 0) && (
        <div className="telemetry-subsection">
          <span className="telemetry-label">Subtask Breakdown</span>
          <div className="subtask-pills-summary">
            {completedSubtasks.length > 0 && (
              <span className="status-pill status-completed">
                Completed: {completedSubtasks.length}
              </span>
            )}
            {pendingSubtasks.length > 0 && (
              <span className="status-pill status-pending">
                Pending: {pendingSubtasks.length}
              </span>
            )}
            {failedSubtasks.length > 0 && (
              <span className="status-pill status-failed">
                Failed: {failedSubtasks.length}
              </span>
            )}
          </div>
        </div>
      )}

      {replanHistory.length > 0 && (
        <div className="telemetry-subsection">
          <span className="telemetry-label">Adaptive Replanning</span>
          <ul className="recovery-list">
            {replanHistory.map((rp, idx) => (
              <li key={`replan-${idx}`} className="recovery-item">
                <strong>Replan #{rp.attempt}</strong>: {rp.reason}
              </li>
            ))}
          </ul>
        </div>
      )}

      {execution.limit_reached_reason && (
        <div className="alert alert-warning top-gap-sm" role="status">
          {execution.limit_reached_reason}
        </div>
      )}

      {pagesVisited.length > 0 && (
        <div className="telemetry-subsection">
          <span className="telemetry-label">Visited URLs</span>
          <ul className="url-list">
            {pagesVisited.map((url) => (
              <li key={url} className="url-item">
                {url}
              </li>
            ))}
          </ul>
        </div>
      )}

      {searchResults.length > 0 && (
        <div className="telemetry-subsection">
          <span className="telemetry-label">Verified Web Search Results ({searchResults.length})</span>
          <ul className="url-list">
            {searchResults.map((hit, idx) => (
              <li key={`${hit.url}-${idx}`} className="url-item">
                <strong>{hit.title}</strong> —{" "}
                <a href={hit.url} target="_blank" rel="noreferrer" className="link-button">
                  {hit.url}
                </a>
                {hit.description ? ` (${hit.description.slice(0, 120)})` : ""}
              </li>
            ))}
          </ul>
        </div>
      )}

      {(() => {
        const pendingEmailDrafts = emailDrafts.filter(
          (d) => d.status === "draft" || d.status === "approved"
        );
        if (pendingEmailDrafts.length === 0) return null;
        return (
          <div className="alert alert-info top-gap-sm" role="status">
            Prepared {pendingEmailDrafts.length} editable email draft(s). Review
            below and click <strong>Approve &amp; Send Email</strong> (never
            sent automatically).
          </div>
        );
      })()}

      {recoveryEvents.length > 0 && (
        <div className="telemetry-subsection">
          <span className="telemetry-label">Error Recovery Log</span>
          <ul className="recovery-list">
            {recoveryEvents.map((ev, idx) => (
              <li key={`${ev.url}-${idx}`} className="recovery-item">
                <strong>{ev.url}</strong>: {ev.error} → <em>{ev.recovery}</em>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  );
}
