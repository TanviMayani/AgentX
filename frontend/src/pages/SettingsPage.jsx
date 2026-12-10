import StatusPill from "../components/StatusPill.jsx";
import { RefreshIcon } from "../components/Icons.jsx";

export default function SettingsPage({
  user,
  systemStatus,
  loading,
  onRefresh,
}) {
  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">Settings</h1>
          <p className="page-subtitle">
            Account profile and local AI engine status (no secrets or credentials are displayed).
          </p>
        </div>
        <button
          type="button"
          className="secondary-button icon-button"
          onClick={onRefresh}
          disabled={loading}
        >
          <RefreshIcon size={16} />
          <span>{loading ? "Checking..." : "Check Status"}</span>
        </button>
      </div>

      <div className="two-col-grid">
        <section className="panel">
          <h2 className="panel-title">User Profile</h2>
          <dl className="kv-list">
            <div className="kv-row">
              <dt>Name</dt>
              <dd>{user?.name || "—"}</dd>
            </div>
            <div className="kv-row">
              <dt>Email</dt>
              <dd>{user?.email || "—"}</dd>
            </div>
            <div className="kv-row">
              <dt>Authentication Method</dt>
              <dd>{systemStatus?.auth_method || "JWT Session"}</dd>
            </div>
          </dl>
        </section>

        <section className="panel">
          <h2 className="panel-title">Local AI Runtime</h2>
          <dl className="kv-list">
            <div className="kv-row">
              <dt>AI Model</dt>
              <dd>{systemStatus?.ai_model || "Loading..."}</dd>
            </div>
            <div className="kv-row">
              <dt>Ollama Connection</dt>
              <dd>
                <StatusPill
                  status={systemStatus?.ollama_status || "unreachable"}
                />
              </dd>
            </div>
            <div className="kv-row">
              <dt>Model Available Locally</dt>
              <dd>{systemStatus?.ollama_model_ready ? "Yes" : "No"}</dd>
            </div>
          </dl>
        </section>
      </div>
    </div>
  );
}
