import { useEffect, useState } from "react";
import { emailsApi, extractApiError, gmailApi } from "../api/client.js";
import StatusPill from "../components/StatusPill.jsx";
import { TrashIcon } from "../components/Icons.jsx";

const STATUS_FILTERS = [
  { id: "all", label: "All" },
  { id: "draft", label: "Drafts" },
  { id: "approved", label: "Approved" },
  { id: "sent", label: "Sent" },
  { id: "failed", label: "Failed" },
];

export default function EmailPage({
  gmailStatus,
  emails,
  oauthNotice,
  loading,
  onRefresh,
  onDataChanged,
}) {
  const [filterStatus, setFilterStatus] = useState("all");
  const [selectedId, setSelectedId] = useState(null);

  const [companyName, setCompanyName] = useState("");
  const [recipientEmail, setRecipientEmail] = useState("");
  const [ccEmails, setCcEmails] = useState("");
  const [bccEmails, setBccEmails] = useState("");
  const [subject, setSubject] = useState("");
  const [body, setBody] = useState("");

  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");

  const selectedDraft = emails.find((e) => e.id === selectedId) || null;

  useEffect(() => {
    if (selectedId === null && emails.length > 0) {
      setSelectedId(emails[0].id);
    }
  }, [emails, selectedId]);

  useEffect(() => {
    if (selectedDraft) {
      setCompanyName(selectedDraft.company_name || "");
      setRecipientEmail(selectedDraft.recipient_email || "");
      setCcEmails(selectedDraft.cc_emails || "");
      setBccEmails(selectedDraft.bcc_emails || "");
      setSubject(selectedDraft.subject || "");
      setBody(selectedDraft.body || "");
    }
  }, [selectedDraft?.id, selectedDraft?.updated_at, selectedDraft?.status]);

  const hasUnsavedChanges =
    selectedDraft &&
    (companyName !== (selectedDraft.company_name || "") ||
      recipientEmail !== (selectedDraft.recipient_email || "") ||
      ccEmails !== (selectedDraft.cc_emails || "") ||
      bccEmails !== (selectedDraft.bcc_emails || "") ||
      subject !== (selectedDraft.subject || "") ||
      body !== (selectedDraft.body || ""));

  const canSendNow =
    Boolean(gmailStatus?.connected) &&
    Boolean(selectedDraft?.is_approved) &&
    selectedDraft?.status === "approved" &&
    !hasUnsavedChanges &&
    !busy;

  const filteredEmails =
    filterStatus === "all"
      ? emails
      : emails.filter((item) => item.status === filterStatus);

  const handleConnectGmail = async () => {
    setBusy(true);
    setError("");
    try {
      const res = await gmailApi.connect();
      window.location.href = res.auth_url;
    } catch (err) {
      setError(extractApiError(err, "Could not start Gmail authorization."));
      setBusy(false);
    }
  };

  const handleDisconnectGmail = async () => {
    setBusy(true);
    setError("");
    try {
      await gmailApi.disconnect();
      setNotice("Gmail connection disconnected.");
      if (onDataChanged) await onDataChanged();
    } catch (err) {
      setError(extractApiError(err, "Failed to disconnect Gmail."));
    } finally {
      setBusy(false);
    }
  };

  const handleNewDraft = async () => {
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const created = await emailsApi.createDraft({
        company_name: "",
        recipient_email: "",
        subject: "New Email Draft",
        body: "Hello,\n\n",
      });
      if (onDataChanged) await onDataChanged();
      setSelectedId(created.id);
    } catch (err) {
      setError(extractApiError(err, "Could not create a blank draft."));
    } finally {
      setBusy(false);
    }
  };

  const handleSaveDraft = async (event) => {
    event.preventDefault();
    if (!selectedDraft) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await emailsApi.update(selectedDraft.id, {
        company_name: companyName,
        recipient_email: recipientEmail,
        cc_emails: ccEmails,
        bcc_emails: bccEmails,
        subject,
        body,
      });
      setNotice(
        "Draft saved. Any edits require fresh final approval before sending."
      );
      if (onDataChanged) await onDataChanged();
    } catch (err) {
      setError(extractApiError(err, "Could not save draft changes."));
    } finally {
      setBusy(false);
    }
  };

  const handleApproveDraft = async () => {
    if (!selectedDraft) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      if (hasUnsavedChanges) {
        await emailsApi.update(selectedDraft.id, {
          company_name: companyName,
          recipient_email: recipientEmail,
          cc_emails: ccEmails,
          bcc_emails: bccEmails,
          subject,
          body,
        });
      }
      await emailsApi.approve(selectedDraft.id);
      setNotice(
        "Final recipient, subject, and message approved. You may now click Send Email."
      );
      if (onDataChanged) await onDataChanged();
    } catch (err) {
      setError(extractApiError(err, "Could not approve email draft."));
    } finally {
      setBusy(false);
    }
  };

  const handleApproveAndSend = async () => {
    if (!selectedDraft || !gmailStatus?.connected) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const sent = await emailsApi.approveAndSend(selectedDraft.id, {
        company_name: companyName,
        recipient_email: recipientEmail,
        cc_emails: ccEmails,
        bcc_emails: bccEmails,
        subject,
        body,
      });
      setNotice(
        `Approved and sent via Gmail API (Message ID: ${sent.gmail_message_id}). Acceptance by Gmail confirms Google accepted the message, not guaranteed inbox delivery.`
      );
      if (onDataChanged) await onDataChanged();
    } catch (err) {
      setError(extractApiError(err, "Approve and send failed."));
      if (onDataChanged) await onDataChanged();
    } finally {
      setBusy(false);
    }
  };

  const handleSendEmail = async () => {
    if (!selectedDraft || !canSendNow) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const sent = await emailsApi.send(selectedDraft.id);
      setNotice(
        `Email accepted by Gmail API (Message ID: ${sent.gmail_message_id}). Acceptance by Gmail confirms Google accepted the message, not guaranteed inbox delivery.`
      );
      if (onDataChanged) await onDataChanged();
    } catch (err) {
      setError(extractApiError(err, "Gmail sending failed."));
      if (onDataChanged) await onDataChanged();
    } finally {
      setBusy(false);
    }
  };

  const handleDelete = async () => {
    if (!selectedDraft || busy) return;
    const ok = window.confirm(
      `Delete email #${selectedDraft.id}? This removes it from your history permanently.`
    );
    if (!ok) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await emailsApi.remove(selectedDraft.id);
      setSelectedId(null);
      setNotice("Email deleted.");
      if (onDataChanged) await onDataChanged();
    } catch (err) {
      setError(extractApiError(err, "Could not delete email."));
    } finally {
      setBusy(false);
    }
  };

  const handleDiscard = async () => {
    if (!selectedDraft) return;
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await emailsApi.discard(selectedDraft.id);
      setNotice("Draft discarded.");
      if (onDataChanged) await onDataChanged();
    } catch (err) {
      setError(extractApiError(err, "Could not discard draft."));
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">Gmail & Email Composer</h1>
          <p className="page-subtitle">
            Connect your matching Google account, review AI-prepared drafts, approve final recipients & content, and track sent history.
          </p>
        </div>

        <button
          type="button"
          className="secondary-button"
          onClick={onRefresh}
          disabled={loading || busy}
        >
          {loading ? "Refreshing..." : "Refresh"}
        </button>
      </div>

      {oauthNotice && (
        <div
          className={`alert ${
            oauthNotice.type === "error" ? "alert-error" : "alert-info"
          }`}
          role="status"
        >
          {oauthNotice.message}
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

      <section className="panel">
        <div className="panel-header">
          <div>
            <h2 className="panel-title">Gmail Connection</h2>
            <p className="meta-line">
              {gmailStatus?.connected
                ? `Connected Gmail Account: ${gmailStatus.gmail_email}`
                : gmailStatus?.message || "Not connected"}
            </p>
          </div>

          <div className="action-row">
            <StatusPill status={gmailStatus?.connected ? "connected" : gmailStatus?.status || "disconnected"} />
            {gmailStatus?.connected ? (
              <button
                type="button"
                className="secondary-button"
                onClick={handleDisconnectGmail}
                disabled={busy}
              >
                Disconnect Gmail
              </button>
            ) : (
              <button
                type="button"
                className="primary-button"
                onClick={handleConnectGmail}
                disabled={busy || !gmailStatus?.oauth_configured}
              >
                Connect Gmail Account
              </button>
            )}
          </div>
        </div>

        <p className="meta-line">
          Gmail OAuth requires granting send permission using the exact same Google email as your AgentX login.
          Tokens are encrypted at rest on the backend and never shared with the frontend or Qwen.
        </p>
      </section>

      <div className="chat-layout">
        <aside className="conversation-sidebar">
          <button
            type="button"
            className="primary-button full-width"
            onClick={handleNewDraft}
            disabled={busy}
          >
            + New Draft
          </button>

          <div className="example-chips">
            {STATUS_FILTERS.map((f) => (
              <button
                key={f.id}
                type="button"
                className={`chip-button ${
                  filterStatus === f.id ? "chip-button-active" : ""
                }`}
                onClick={() => setFilterStatus(f.id)}
              >
                {f.label}
              </button>
            ))}
          </div>

          <div className="conversation-list">
            {filteredEmails.length === 0 ? (
              <p className="empty-state">No emails in this filter.</p>
            ) : (
              filteredEmails.map((item) => (
                <button
                  key={item.id}
                  type="button"
                  className={`conversation-item ${
                    selectedId === item.id ? "conversation-item-active" : ""
                  }`}
                  onClick={() => {
                    setSelectedId(item.id);
                    setError("");
                    setNotice("");
                  }}
                >
                  <span className="conversation-title">
                    {item.subject || "Untitled"}
                  </span>
                  <span className="conversation-meta">
                    {item.recipient_email || "No recipient"} · {item.status}
                  </span>
                </button>
              ))
            )}
          </div>
        </aside>

        <section className="panel">
          {!selectedDraft ? (
            <p className="empty-state">
              Select a draft or history item on the left, or click + New Draft.
            </p>
          ) : (
            <form onSubmit={handleSaveDraft} className="page-stack">
              <div className="panel-header">
                <h2 className="panel-title">
                  Email #{selectedDraft.id}{" "}
                  {selectedDraft.company_name
                    ? `· ${selectedDraft.company_name}`
                    : ""}
                </h2>
                <div className="action-row">
                  <StatusPill status={selectedDraft.status} />
                  <button
                    type="button"
                    className="reject-button icon-button"
                    onClick={handleDelete}
                    disabled={busy || selectedDraft.status === "sending"}
                    title="Delete this email"
                  >
                    <TrashIcon size={14} />
                    <span>Delete</span>
                  </button>
                </div>
              </div>

              {selectedDraft.selection_reason && (
                <div className="alert alert-info">
                  <strong>Recipient rationale:</strong>{" "}
                  {selectedDraft.selection_reason}
                  {selectedDraft.source_url && (
                    <>
                      {" "}
                      (Source:{" "}
                      <a
                        href={selectedDraft.source_url}
                        target="_blank"
                        rel="noreferrer"
                        className="link-button"
                      >
                        {selectedDraft.source_url}
                      </a>
                      )
                    </>
                  )}
                </div>
              )}

              {selectedDraft.attachment_filename && (
                <div className="attachment-pill">
                  Attachment: <strong>{selectedDraft.attachment_filename}</strong> (auto-attached on send)
                </div>
              )}

              {selectedDraft.status === "sent" && (
                <div className="result-box">
                  <p className="meta-line">
                    <strong>Gmail Message ID:</strong>{" "}
                    {selectedDraft.gmail_message_id}
                  </p>
                  <p className="meta-line">{selectedDraft.delivery_note}</p>
                </div>
              )}

              {selectedDraft.error_message && (
                <div className="alert alert-error">
                  {selectedDraft.error_message}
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
                    placeholder="recruiter@company.com"
                    disabled={busy || selectedDraft.status === "sent"}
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
                    disabled={busy || selectedDraft.status === "sent"}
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
                    disabled={busy || selectedDraft.status === "sent"}
                  />
                </label>

                <label className="field-block">
                  <span className="form-label">Subject</span>
                  <input
                    type="text"
                    className="text-input"
                    value={subject}
                    onChange={(e) => setSubject(e.target.value)}
                    disabled={busy || selectedDraft.status === "sent"}
                  />
                </label>
              </div>

              <label className="field-block">
                <span className="form-label">Message Body</span>
                <textarea
                  className="task-textarea"
                  rows={8}
                  value={body}
                  onChange={(e) => setBody(e.target.value)}
                  disabled={busy || selectedDraft.status === "sent"}
                />
              </label>

              {hasUnsavedChanges && selectedDraft.is_approved && (
                <div className="alert alert-warning">
                  You edited this message. Saving or modifying content invalidates
                  the previous approval — please re-approve before sending.
                </div>
              )}

              {selectedDraft.status !== "sent" && (
                <div className="action-row">
                  <button
                    type="button"
                    className="approve-button"
                    onClick={handleApproveAndSend}
                    disabled={
                      busy ||
                      selectedDraft.status === "discarded" ||
                      !gmailStatus?.connected ||
                      !recipientEmail.trim() ||
                      !subject.trim() ||
                      !body.trim()
                    }
                    title={
                      !gmailStatus?.connected
                        ? "Connect your Gmail account first"
                        : "Approve final email and send immediately via Gmail API"
                    }
                  >
                    {busy ? "Sending..." : "Approve & Send Email"}
                  </button>

                  <button
                    type="submit"
                    className="secondary-button"
                    disabled={busy || selectedDraft.status === "discarded"}
                  >
                    Save Draft
                  </button>

                  {selectedDraft.is_approved && !hasUnsavedChanges && (
                    <button
                      type="button"
                      className="primary-button"
                      onClick={handleSendEmail}
                      disabled={!canSendNow}
                    >
                      Send Approved Email
                    </button>
                  )}

                  <button
                    type="button"
                    className="reject-button"
                    onClick={handleDiscard}
                    disabled={busy || selectedDraft.status === "discarded"}
                  >
                    Discard
                  </button>
                </div>
              )}
            </form>
          )}
        </section>
      </div>
    </div>
  );
}
