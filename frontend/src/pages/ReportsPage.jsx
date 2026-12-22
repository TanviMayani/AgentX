import { useState } from "react";
import { reportsApi, extractApiError } from "../api/client.js";
import { DownloadIcon, RefreshIcon, TrashIcon } from "../components/Icons.jsx";

export default function ReportsPage({
  reports,
  loading,
  onRefresh,
  onDownloadReport,
  onSelectTask,
}) {
  const [deletingId, setDeletingId] = useState(null);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const handleDeleteReport = async (report) => {
    if (deletingId !== null) return;
    const ok = window.confirm(
      `Delete report "${report.filename}"? The saved Excel file will be removed permanently.`
    );
    if (!ok) return;
    setDeletingId(report.id);
    setError("");
    setNotice("");
    try {
      await reportsApi.remove(report.id);
      setNotice(`Report "${report.filename}" deleted.`);
      if (onRefresh) await onRefresh();
    } catch (err) {
      setError(extractApiError(err, "Could not delete report."));
    } finally {
      setDeletingId(null);
    }
  };

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">Reports</h1>
          <p className="page-subtitle">
            Download formatted Excel (.xlsx) workbooks generated from your completed tasks.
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
      {notice && (
        <div className="alert alert-info" role="status">
          {notice}
        </div>
      )}

      <section className="panel">
        {reports.length === 0 ? (
          <p className="empty-text">
            No Excel reports have been generated yet. Run a task asking for an Excel report or generate one from a completed task.
          </p>
        ) : (
          <div className="task-table-wrap">
            <table className="data-table">
              <thead>
                <tr>
                  <th>Filename</th>
                  <th>Related Task</th>
                  <th>Dimensions</th>
                  <th>Created</th>
                  <th>Download</th>
                  <th>Delete</th>
                </tr>
              </thead>
              <tbody>
                {reports.map((report) => (
                  <tr key={report.id}>
                    <td className="filename-cell">{report.filename}</td>
                    <td className="desc-cell">
                      <button
                        type="button"
                        className="link-button left-align"
                        onClick={() => onSelectTask(report.task_id)}
                      >
                        #{report.task_id} ·{" "}
                        {report.task_description || report.title}
                      </button>
                    </td>
                    <td>
                      {report.row_count} rows × {report.column_count} cols
                    </td>
                    <td className="date-cell">
                      {new Date(report.created_at).toLocaleString()}
                    </td>
                    <td>
                      <button
                        type="button"
                        className="primary-button icon-button"
                        onClick={() => onDownloadReport(report)}
                      >
                        <DownloadIcon size={15} />
                        <span>Download</span>
                      </button>
                    </td>
                    <td>
                      <button
                        type="button"
                        className="reject-button icon-button"
                        disabled={deletingId !== null}
                        title={`Delete ${report.filename}`}
                        aria-label={`Delete ${report.filename}`}
                        onClick={() => handleDeleteReport(report)}
                      >
                        <TrashIcon size={14} />
                        <span>{deletingId === report.id ? "Deleting..." : "Delete"}</span>
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
