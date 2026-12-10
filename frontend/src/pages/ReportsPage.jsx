import { DownloadIcon, RefreshIcon } from "../components/Icons.jsx";

export default function ReportsPage({
  reports,
  loading,
  onRefresh,
  onDownloadReport,
  onSelectTask,
}) {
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
