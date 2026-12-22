import { useEffect, useRef, useState } from "react";
import {
  conversationsApi,
  extractApiError,
  tasksApi,
} from "../api/client.js";
import ExecutionTimeline from "../components/ExecutionTimeline.jsx";
import InlineEmailApproval from "../components/InlineEmailApproval.jsx";
import ResearchTelemetry from "../components/ResearchTelemetry.jsx";
import ResultText from "../components/ResultText.jsx";
import StatusPill from "../components/StatusPill.jsx";
import { DownloadIcon, PlayIcon, TrashIcon } from "../components/Icons.jsx";
import { formatStepResult } from "../utils/formatStepResult.js";
import { ensureNotificationPermission } from "../utils/notifications.js";

const SAMPLE_PROMPTS = [
  "Open https://example.com and explain what the website contains.",
  "Research https://example.com and https://www.iana.org/help/example-domains and prepare an Excel report.",
  "Open https://example.com and click the Learn more link",
];

export default function AssistantPage({
  conversations = [],
  gmailStatus,
  onConnectGmail,
  onDataChanged,
  onNavigate,
  onDownloadReport,
}) {
  const [selectedConversationId, setSelectedConversationId] = useState(null);
  const [chatMessages, setChatMessages] = useState([]);
  const [loadingChat, setLoadingChat] = useState(false);
  const [chatInput, setChatInput] = useState("");
  const [sendingChat, setSendingChat] = useState(false);
  const [chatNotice, setChatNotice] = useState("");
  const [chatError, setChatError] = useState("");

  const [prompt, setPrompt] = useState("");
  const [budgetPreset, setBudgetPreset] = useState("max");
  const [submitting, setSubmitting] = useState(false);
  const [phaseLabel, setPhaseLabel] = useState("");
  const [error, setError] = useState("");
  const [plannedTask, setPlannedTask] = useState(null);
  const [execution, setExecution] = useState(null);
  const deletedConversationIdsRef = useRef(new Set());

  useEffect(() => {
    // Drop tombstone ids once the server list no longer contains them.
    if (deletedConversationIdsRef.current.size > 0) {
      const presentIds = new Set(conversations.map((c) => c.id));
      for (const id of Array.from(deletedConversationIdsRef.current)) {
        if (!presentIds.has(id)) {
          deletedConversationIdsRef.current.delete(id);
        }
      }
    }
    const available = conversations.filter(
      (c) => !deletedConversationIdsRef.current.has(c.id)
    );
    if (selectedConversationId === null && available.length > 0) {
      setSelectedConversationId(available[0].id);
    }
  }, [conversations, selectedConversationId]);

  useEffect(() => {
    if (!selectedConversationId) {
      setChatMessages([]);
      return;
    }

    let cancelled = false;
    async function loadMessages() {
      setLoadingChat(true);
      setChatError("");
      try {
        const detail = await conversationsApi.get(selectedConversationId);
        if (!cancelled) {
          setChatMessages(detail.messages || []);
        }
      } catch (err) {
        if (!cancelled) {
          setChatError(
            extractApiError(err, "Could not load conversation history.")
          );
        }
      } finally {
        if (!cancelled) {
          setLoadingChat(false);
        }
      }
    }

    loadMessages();
    return () => {
      cancelled = true;
    };
  }, [selectedConversationId]);

  const handleNewChat = async () => {
    if (sendingChat) return;
    setChatError("");
    setChatNotice("");
    try {
      const created = await conversationsApi.create();
      setSelectedConversationId(created.id);
      setChatMessages([]);
      if (onDataChanged) {
        await onDataChanged();
      }
    } catch (err) {
      setChatError(extractApiError(err, "Could not start a new chat."));
    }
  };

  const handleDeleteChat = async (conversationId) => {
    if (!conversationId || sendingChat) return;
    setChatError("");
    setChatNotice("");
    // Hide it locally right away so it is not auto-selected again before refresh.
    deletedConversationIdsRef.current.add(conversationId);
    try {
      await conversationsApi.remove(conversationId);
      if (selectedConversationId === conversationId) {
        const remaining = conversations.filter(
          (c) =>
            c.id !== conversationId &&
            !deletedConversationIdsRef.current.has(c.id)
        );
        setSelectedConversationId(remaining[0]?.id ?? null);
        setChatMessages([]);
      }
      setChatNotice(`Deleted conversation #${conversationId}.`);
      if (onDataChanged) {
        await onDataChanged();
      }
    } catch (err) {
      deletedConversationIdsRef.current.delete(conversationId);
      setChatError(extractApiError(err, "Could not delete chat."));
    }
  };

  const handleSendChat = async (event) => {
    event.preventDefault();
    if (sendingChat) return;

    const trimmed = chatInput.trim();
    if (!trimmed) {
      setChatError("Please enter a message to send.");
      return;
    }

    setSendingChat(true);
    setChatError("");
    setChatNotice("");
    // Clear the box right away so the typed text does not stay while sending.
    setChatInput("");

    try {
      let targetConversationId = selectedConversationId;
      if (!targetConversationId) {
        const created = await conversationsApi.create();
        targetConversationId = created.id;
        setSelectedConversationId(targetConversationId);
      }

      const res = await conversationsApi.sendMessage(
        targetConversationId,
        trimmed
      );
      setChatMessages((prev) => [
        ...prev,
        res.user_message,
        res.assistant_message,
      ]);

      if (res.extracted_memories?.length > 0) {
        setChatNotice(
          `Saved ${res.extracted_memories.length} preference(s) to Persistent Memory.`
        );
      }

      if (onDataChanged) {
        await onDataChanged();
      }
    } catch (err) {
      // Put the text back so the user does not lose it after a failed send.
      setChatInput((current) => (current ? current : trimmed));
      setChatError(
        extractApiError(
          err,
          "Could not send message. Verify the backend and Ollama are running."
        )
      );
    } finally {
      setSendingChat(false);
    }
  };

  const handleSubmit = async (event) => {
    event.preventDefault();
    if (submitting) return;

    const trimmed = prompt.trim();
    if (!trimmed) {
      setError("Please describe the task you want AgentX to perform.");
      return;
    }

    setError("");
    setPlannedTask(null);
    setExecution(null);
    setSubmitting(true);

    try {
      setPhaseLabel("Creating task and generating LangGraph plan via Qwen 2.5 7B...");
      const created = await tasksApi.create(trimmed, selectedConversationId);
      setPlannedTask(created);

      const budgetConfig =
        budgetPreset === "min"
          ? { ops: 12, pages: 5 }
          : budgetPreset === "auto"
            ? { ops: 40, pages: 15 }
            : { ops: 80, pages: 30 };

      ensureNotificationPermission();
      window.dispatchEvent(
        new CustomEvent("agentx:task-started", { detail: { taskId: created.id } })
      );
      setPhaseLabel("Executing multi-page research & report workflow via Playwright MCP...");
      await tasksApi.execute(created.id, budgetConfig.ops, budgetConfig.pages);

      const latestExec = await tasksApi.getExecution(created.id);
      const latestTask = await tasksApi.get(created.id);
      setPlannedTask(latestTask);
      setExecution(latestExec);
      setPhaseLabel("");

      if (onDataChanged) {
        await onDataChanged();
      }
    } catch (err) {
      setError(
        extractApiError(
          err,
          "Failed to run task. Verify the backend and Ollama are running."
        )
      );
      setPhaseLabel("");
    } finally {
      setSubmitting(false);
    }
  };

  useEffect(() => {
    if (!submitting || !plannedTask?.id) return;
    let active = true;
    const pollId = window.setInterval(async () => {
      if (!active || document.hidden) return;
      try {
        const liveExec = await tasksApi.getExecution(plannedTask.id);
        if (active && liveExec) {
          setExecution(liveExec);
          if (liveExec.current_action) {
            setPhaseLabel(`Live: ${liveExec.current_action}`);
          }
        }
      } catch {
        // Ignore transient poll errors while task execution is in flight
      }
    }, 2500);

    return () => {
      active = false;
      window.clearInterval(pollId);
    };
  }, [submitting, plannedTask?.id]);

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">AI Assistant</h1>
          <p className="page-subtitle">
            Continue persistent chats with memory context, or launch autonomous Playwright MCP tasks.
          </p>
        </div>
      </div>

      <div className="chat-layout">
        <aside className="conversation-sidebar">
          <button
            type="button"
            className="primary-button full-width"
            onClick={handleNewChat}
            disabled={sendingChat}
          >
            + New Chat
          </button>

          <div className="conversation-list">
            {conversations.length === 0 ? (
              <p className="empty-state">
                No conversations yet. Start a New Chat or send a message.
              </p>
            ) : (
              conversations
                .filter((conv) => !deletedConversationIdsRef.current.has(conv.id))
                .map((conv) => (
                  <button
                    key={conv.id}
                    type="button"
                    className={`conversation-item ${
                      selectedConversationId === conv.id
                        ? "conversation-item-active"
                        : ""
                    }`}
                    onClick={() => {
                      setSelectedConversationId(conv.id);
                      setChatNotice("");
                    }}
                  >
                    <span className="conversation-title">
                      {conv.preview || `Chat #${conv.id}`}
                    </span>
                    <span className="conversation-meta">
                      {conv.message_count} messages ·{" "}
                      {new Date(conv.created_at).toLocaleString()}
                    </span>
                  </button>
                ))
            )}
          </div>
        </aside>

        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">
              {selectedConversationId
                ? `Conversation #${selectedConversationId}`
                : "New Conversation"}
            </h2>
            {selectedConversationId && (
              <button
                type="button"
                className="reject-button icon-button"
                onClick={() => handleDeleteChat(selectedConversationId)}
                disabled={sendingChat}
              >
                <TrashIcon size={14} />
                <span>Delete Chat</span>
              </button>
            )}
          </div>

          {chatError && (
            <div className="alert alert-error bottom-gap" role="alert">
              {chatError}
            </div>
          )}

          {chatNotice && (
            <div className="alert alert-info bottom-gap">
              {chatNotice}
            </div>
          )}

          <div className="chat-thread">
            {loadingChat ? (
              <p className="empty-state">Loading conversation history...</p>
            ) : chatMessages.length === 0 ? (
              <p className="empty-state">
                Send a message to discuss goals or share preferences (e.g., preferred job locations, tech stack, or reporting style).
              </p>
            ) : (
              chatMessages.map((msg) => (
                <div
                  key={msg.id}
                  className={`chat-bubble ${
                    msg.role === "user"
                      ? "chat-bubble-user"
                      : "chat-bubble-assistant"
                  }`}
                >
                  <span className="chat-role-label">
                    {msg.role === "user" ? "You" : "AgentX"}
                  </span>
                  {msg.content}
                </div>
              ))
            )}
          </div>

          <form onSubmit={handleSendChat} className="chat-input-row">
            <input
              type="text"
              className="text-input"
              value={chatInput}
              onChange={(e) => setChatInput(e.target.value)}
              placeholder="Ask AgentX or share a preference (e.g., I prefer remote Python internships)..."
              disabled={sendingChat}
            />
            <button
              type="submit"
              className="primary-button"
              disabled={sendingChat || !chatInput.trim()}
            >
              {sendingChat ? "Sending..." : "Send Message"}
            </button>
          </form>
        </section>
      </div>

      <section className="panel">
        <form onSubmit={handleSubmit} className="assistant-form">
          <label htmlFor="task-prompt" className="form-label">
            Task Prompt
          </label>
          <textarea
            id="task-prompt"
            className="task-textarea"
            rows={4}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            placeholder="Example: Open https://example.com, collect the important website information, and prepare an Excel report."
            disabled={submitting}
          />

          <div className="sample-prompts">
            <span className="sample-label">Examples:</span>
            {SAMPLE_PROMPTS.map((sample) => (
              <button
                key={sample}
                type="button"
                className="chip-button"
                disabled={submitting}
                onClick={() => setPrompt(sample)}
              >
                {sample}
              </button>
            ))}
          </div>

          <div className="assistant-actions">
            <select
              className="select-input"
              value={budgetPreset}
              onChange={(e) => setBudgetPreset(e.target.value)}
              disabled={submitting}
              aria-label="Execution budget preset"
            >
              <option value="min">Quick Min (12 ops · 5 pages)</option>
              <option value="auto">Balanced (40 ops · 15 pages)</option>
              <option value="max">Deep Max (80 ops · 30 pages)</option>
            </select>
            <button
              type="submit"
              className="primary-button icon-button"
              disabled={submitting}
            >
              <PlayIcon size={16} />
              <span>{submitting ? "Running AgentX..." : "Submit & Execute Task"}</span>
            </button>
            {phaseLabel && <span className="phase-note">{phaseLabel}</span>}
          </div>
        </form>

        {error && (
          <div className="alert alert-error top-gap" role="alert">
            {error}
          </div>
        )}
      </section>

      {plannedTask && (
        <div className="two-col-grid">
          <section className="panel">
            <div className="panel-header">
              <h2 className="panel-title">
                Task #{plannedTask.id} · Plan & Outcome
              </h2>
              <StatusPill status={execution?.status || plannedTask.status} />
            </div>

            <p className="task-quote">{plannedTask.task_description}</p>

            {execution && <ResearchTelemetry execution={execution} />}

            <h3 className="sub-heading">Saved Steps</h3>
            <ul className="steps-list">
              {(execution?.steps?.length ? execution.steps : plannedTask.plan || []).map(
                (step) => (
                  <li key={step.id || step.step_number} className="step-item">
                    <span className="step-num">#{step.step_number}</span>
                    <div className="step-text-wrap">
                      <span className="step-desc">{step.description}</span>
                      {step.result && (
                        <span className="step-result-preview">
                          {(() => {
                            const formatted = formatStepResult(step.result);
                            return formatted.length > 220
                              ? `${formatted.slice(0, 220)}...`
                              : formatted;
                          })()}
                        </span>
                      )}
                    </div>
                    <StatusPill status={step.status} />
                  </li>
                )
              )}
            </ul>

            {execution && (
              <div className="result-box">
                <h3 className="sub-heading">Final Result</h3>
                {(execution.generated_email_drafts || []).some(
                  (d) => d.status === "draft" || d.status === "approved"
                ) && (
                  <div className="alert alert-info bottom-gap" role="status">
                    Email approval ready below — review recipients/message and click Approve &amp; Send Email (or Discard).
                  </div>
                )}
                <ResultText
                  text={
                    execution.final_answer ||
                    execution.approval_reason ||
                    "Task execution updated."
                  }
                />

                {execution.status === "approval_required" &&
                  execution.pending_approval && (
                    <button
                      type="button"
                      className="primary-button"
                      onClick={() => onNavigate("approvals")}
                    >
                      Go to Approvals to Decide
                    </button>
                  )}

                {execution.reports?.length > 0 && (
                  <div className="reports-row">
                    {execution.reports.map((rep) => (
                      <button
                        key={rep.id}
                        type="button"
                        className="secondary-button icon-button"
                        onClick={() => onDownloadReport(rep)}
                      >
                        <DownloadIcon size={15} />
                        <span>Download {rep.filename}</span>
                      </button>
                    ))}
                  </div>
                )}

                <InlineEmailApproval
                  drafts={execution.generated_email_drafts || []}
                  gmailStatus={gmailStatus}
                  onConnectGmail={onConnectGmail}
                  onDraftUpdated={async () => {
                    if (plannedTask?.id) {
                      try {
                        const refreshedExec = await tasksApi.getExecution(plannedTask.id);
                        setExecution(refreshedExec);
                      } catch {
                        // Leave existing view intact if refresh fails
                      }
                    }
                    if (onDataChanged) await onDataChanged();
                  }}
                />
              </div>
            )}
          </section>

          <section className="panel">
            <div className="panel-header">
              <h2 className="panel-title">Execution Timeline</h2>
            </div>
            <ExecutionTimeline
              task={plannedTask}
              execution={execution}
              steps={plannedTask.plan || []}
            />
          </section>
        </div>
      )}
    </div>
  );
}
