import { useEffect, useState } from "react";
import { emailsApi, extractApiError } from "../api/client.js";
import StatusPill from "./StatusPill.jsx";

function EmailApprovalCard({
  draft,
  gmailStatus,
  onConnectGmail,
  onDraftUpdated,
}) {
  const [recipientEmail, setRecipientEmail] = useState(
    draft.recipient_email || ""
  );
  const [ccEmails, setCcEmails] = useState(draft.cc_emails || "");
  const [bccEmails, setBccEmails] = useState(draft.bcc_emails || "");
  const [subject, setSubject] = useState(draft.subject || "");
  const [body, setBody] = useState(draft.body || "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  useEffect(() => {
    setRecipientEmail(draft.recipient_email || "");
    setCcEmails(draft.cc_emails || "");
    setBccEmails(draft.bcc_emails || "");
    setSubject(draft.subject || "");
    setBody(draft.body || "");
  }, [
    draft.id,
    draft.recipient_email,
    draft.cc_emails,
    draft.bcc_emails,
    draft.subject,
    draft.body,
  ]);

  const isSent = draft.status === "sent";
  const isDiscarded = draft.status === "discarded";
  const isReadOnly = busy || isSent || isDiscarded;
  const gmailConnected = Boolean(gmailStatus?.connected);

  const hasChanges =
    recipientEmail !== (draft.recipient_email || "") ||
    ccEmails !== (draft.cc_emails || "") ||
    bccEmails !== (draft.bcc_emails || "") ||
    subject !== (draft.subject || "") ||
    body !== (draft.body || "");

  const handleSave = async () => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const updated = await emailsApi.update(draft.id, {
        recipient_email: recipientEmail,
        cc_emails: ccEmails,
        bcc_emails: bccEmails,
        subject,
        body,
      });
      setNotice("Draft changes saved.");
      if (onDraftUpdated) await onDraftUpdated(updated);
    } catch (err) {
      setError(extractApiError(err, "Could not save draft changes."));
    } finally {
      setBusy(false);
    }
  };

  const handleApproveAndSend = async () => {
    if (!gmailConnected) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const sent = await emailsApi.approveAndSend(draft.id, {
        recipient_email: recipientEmail,
        cc_emails: ccEmails,
        bcc_emails: bccEmails,
        subject,
        body,
      });
      setNotice(
        `Approved and sent via Gmail API (Message ID: ${sent.gmail_message_id}).`
      );
      if (onDraftUpdated) await onDraftUpdated(sent);
    } catch (err) {
      setError(extractApiError(err, "Failed to approve and send email."));
      if (onDraftUpdated) await onDraftUpdated(null);
    } finally {
      setBusy(false);
    }
  };

  const handleDiscard = async () => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const discarded = await emailsApi.discard(draft.id);
      setNotice("Email draft discarded.");
      if (onDraftUpdated) await onDraftUpdated(discarded);
    } catch (err) {
      setError(extractApiError(err, "Could not discard email draft."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="inline-email-card">
      <div className="panel-header">
        <div>
          <h4 className="sub-heading no-margin">
            Email #{draft.id}
            {draft.company_name ? ` · ${draft.company_name}` : ""}
            {draft.task_id ? ` (Task #${draft.task_id})` : ""}
          </h4>
          {draft.selection_reason && (
            <p className="meta-line top-gap-xs">{draft.selection_reason}</p>
          )}
        </div>
        <StatusPill status={draft.status} />
      </div>

      {draft.attachment_filename && (
        <div className="attachment-pill">
          Attachment: <strong>{draft.attachment_filename}</strong> (auto-attached on send)
        </div>
      )}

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

      {draft.error_message && !error && (
        <div className="alert alert-error">{draft.error_message}</div>
      )}

      {isSent ? (
        <div className="result-box">
          <p className="meta-line">
            <strong>To:</strong> {draft.recipient_email}
          </p>
          <p className="meta-line">
            <strong>Subject:</strong> {draft.subject}
          </p>
          {draft.gmail_message_id && (
            <p className="meta-line">
              <strong>Gmail Message ID:</strong> {draft.gmail_message_id}
            </p>
          )}
          <p className="meta-line">{draft.delivery_note}</p>
        </div>
      ) : isDiscarded ? (
        <p className="empty-text">This draft was discarded.</p>
      ) : (
        <>
          {!gmailConnected && (
            <div className="alert alert-warning inline-gmail-alert">
              <span>
                Connect your Gmail account (matching your login email) to send
                this email right from here.
              </span>
              {onConnectGmail && (
                <button
                  type="button"
                  className="primary-button"
                  onClick={onConnectGmail}
                  disabled={busy || !gmailStatus?.oauth_configured}
                >
                  Connect Gmail Account
                </button>
              )}
            </div>
          )}

          <div className="email-fields-grid">
            <label className="field-block">
              <span className="form-label">To (Recipient)</span>
              <input
                type="text"
                className="text-input"
                value={recipientEmail}
                onChange={(e) => setRecipientEmail(e.target.value)}
                placeholder="recipient@example.com"
                disabled={isReadOnly}
              />
            </label>

            <label className="field-block">
              <span className="form-label">Subject</span>
              <input
                type="text"
                className="text-input"
                value={subject}
                onChange={(e) => setSubject(e.target.value)}
                disabled={isReadOnly}
              />
            </label>

            <label className="field-block">
              <span className="form-label">CC</span>
              <input
                type="text"
                className="text-input"
                value={ccEmails}
                onChange={(e) => setCcEmails(e.target.value)}
                placeholder="Optional CC"
                disabled={isReadOnly}
              />
            </label>

            <label className="field-block">
              <span className="form-label">BCC</span>
              <input
                type="text"
                className="text-input"
                value={bccEmails}
                onChange={(e) => setBccEmails(e.target.value)}
                placeholder="Optional BCC"
                disabled={isReadOnly}
              />
            </label>
          </div>

          <label className="field-block">
            <span className="form-label">Message Body</span>
            <textarea
              className="task-textarea"
              rows={6}
              value={body}
              onChange={(e) => setBody(e.target.value)}
              disabled={isReadOnly}
            />
          </label>

          <div className="action-row">
            <button
              type="button"
              className="approve-button"
              onClick={handleApproveAndSend}
              disabled={
                busy ||
                !gmailConnected ||
                !recipientEmail.trim() ||
                !subject.trim() ||
                !body.trim()
              }
              title={
                !gmailConnected
                  ? "Connect Gmail first to approve and send"
                  : "Approve final email and send immediately via Gmail"
              }
            >
              {busy ? "Sending..." : "Approve & Send Email"}
            </button>

            {hasChanges && (
              <button
                type="button"
                className="secondary-button"
                onClick={handleSave}
                disabled={busy}
              >
                Save Edits
              </button>
            )}

            <button
              type="button"
              className="reject-button"
              onClick={handleDiscard}
              disabled={busy}
            >
              Discard
            </button>
          </div>
        </>
      )}
    </div>
  );
}

export default function InlineEmailApproval({
  drafts = [],
  gmailStatus,
  onConnectGmail,
  onDraftUpdated,
  title = "Email Approval & Sending",
}) {
  if (!Array.isArray(drafts) || drafts.length === 0) {
    return null;
  }

  return (
    <div className="inline-email-section">
      <h3 className="sub-heading">
        {title} ({drafts.length})
      </h3>
      <div className="inline-email-list">
        {drafts.map((draft) => (
          <EmailApprovalCard
            key={draft.id}
            draft={draft}
            gmailStatus={gmailStatus}
            onConnectGmail={onConnectGmail}
            onDraftUpdated={onDraftUpdated}
          />
        ))}
      </div>
    </div>
  );
}
