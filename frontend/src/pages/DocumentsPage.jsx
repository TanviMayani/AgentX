import { useEffect, useState } from "react";
import { documentsApi, extractApiError } from "../api/client.js";
import { DownloadIcon } from "../components/Icons.jsx";
import StatusPill from "../components/StatusPill.jsx";

export default function DocumentsPage({
  documents,
  loading,
  onRefresh,
  onDataChanged,
  onDownloadReport,
}) {
  const [selectedDocId, setSelectedDocId] = useState(null);
  const [selectedDetail, setSelectedDetail] = useState(null);
  const [loadingDetail, setLoadingDetail] = useState(false);

  const [uploading, setUploading] = useState(false);
  const [question, setQuestion] = useState("");
  const [analyzing, setAnalyzing] = useState(false);
  const [qaResult, setQaResult] = useState(null);
  const [exporting, setExporting] = useState(false);
  const [exportMsg, setExportMsg] = useState("");
  const [error, setError] = useState("");

  useEffect(() => {
    if (
      selectedDocId !== null &&
      !documents.some((d) => d.id === selectedDocId)
    ) {
      setSelectedDocId(documents.length > 0 ? documents[0].id : null);
    } else if (selectedDocId === null && documents.length > 0) {
      setSelectedDocId(documents[0].id);
    }
  }, [documents, selectedDocId]);

  useEffect(() => {
    if (!selectedDocId) {
      setSelectedDetail(null);
      return;
    }

    let cancelled = false;
    async function loadDoc() {
      setLoadingDetail(true);
      setError("");
      setQaResult(null);
      setExportMsg("");
      try {
        const detail = await documentsApi.get(selectedDocId);
        if (!cancelled) {
          setSelectedDetail(detail);
        }
      } catch (err) {
        if (!cancelled) {
          setError(extractApiError(err, "Could not load document details."));
        }
      } finally {
        if (!cancelled) {
          setLoadingDetail(false);
        }
      }
    }

    loadDoc();
    return () => {
      cancelled = true;
    };
  }, [selectedDocId]);

  const handleFileChange = async (event) => {
    const file = event.target.files?.[0];
    if (!file) return;

    setUploading(true);
    setError("");
    setExportMsg("");
    try {
      const uploaded = await documentsApi.upload(file);
      if (onDataChanged) {
        await onDataChanged();
      }
      setSelectedDocId(uploaded.id);
    } catch (err) {
      setError(extractApiError(err, "Document upload failed."));
    } finally {
      setUploading(false);
      event.target.value = "";
    }
  };

  const handleAsk = async (event) => {
    event.preventDefault();
    if (!selectedDetail || analyzing) return;
    const trimmed = question.trim();
    if (!trimmed) return;

    setAnalyzing(true);
    setError("");
    try {
      const res = await documentsApi.analyze(selectedDetail.id, trimmed);
      setQaResult(res);
    } catch (err) {
      setError(extractApiError(err, "Could not analyze document."));
    } finally {
      setAnalyzing(false);
    }
  };

  const handleExportExcel = async () => {
    if (!selectedDetail || exporting) return;
    setExporting(true);
    setError("");
    setExportMsg("");
    try {
      const report = await documentsApi.exportExcel(selectedDetail.id);
      setExportMsg(`Created Excel report: ${report.filename}`);
      if (onDataChanged) {
        await onDataChanged();
      }
      if (onDownloadReport) {
        await onDownloadReport(report);
      }
    } catch (err) {
      setError(extractApiError(err, "Could not export document to Excel."));
    } finally {
      setExporting(false);
    }
  };

  const handleDelete = async (docId) => {
    setError("");
    try {
      await documentsApi.remove(docId);
      if (onDataChanged) {
        await onDataChanged();
      } else if (selectedDocId === docId) {
        setSelectedDocId(null);
        setSelectedDetail(null);
      }
    } catch (err) {
      setError(extractApiError(err, "Could not delete document."));
    }
  };

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">Documents & Intelligence</h1>
          <p className="page-subtitle">
            Upload PDF, TXT, DOCX, CSV, or XLSX files (max 10 MB) into your private workspace for analysis and Excel export.
          </p>
        </div>

        <button
          type="button"
          className="secondary-button"
          onClick={onRefresh}
          disabled={loading}
        >
          {loading ? "Refreshing..." : "Refresh"}
        </button>
      </div>

      {error && (
        <div className="alert alert-error" role="alert">
          {error}
        </div>
      )}

      {exportMsg && (
        <div className="alert alert-info" role="status">
          {exportMsg}
        </div>
      )}

      <section className="panel">
        <div className="panel-header">
          <h2 className="panel-title">Upload Document</h2>
          <span className="meta-line">Supported: .pdf, .txt, .docx, .csv, .xlsx</span>
        </div>

        <label className="upload-dropzone">
          <input
            type="file"
            accept=".pdf,.txt,.docx,.csv,.xlsx"
            onChange={handleFileChange}
            disabled={uploading}
          />
          <span>
            {uploading
              ? "Validating signature, extracting content, and summarizing..."
              : "Choose a document to upload and analyze privately"}
          </span>
        </label>
      </section>

      <div className="two-col-grid">
        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">My Documents ({documents.length})</h2>
          </div>

          {documents.length === 0 ? (
            <p className="empty-state">
              No uploaded documents yet. Upload a PDF, DOCX, CSV, XLSX, or TXT file above.
            </p>
          ) : (
            <div className="memory-list">
              {documents.map((doc) => (
                <div
                  key={doc.id}
                  className={`memory-item ${
                    selectedDocId === doc.id ? "conversation-item-active" : ""
                  }`}
                >
                  <div className="memory-item-main">
                    <div className="memory-meta">
                      <StatusPill status="completed" />
                      <span className="meta-line">
                        .{doc.file_type.toUpperCase()} ·{" "}
                        {Math.max(1, Math.round(doc.file_size_bytes / 1024))} KB ·{" "}
                        {doc.table_count} table(s)
                      </span>
                    </div>
                    <button
                      type="button"
                      className="link-button left-align"
                      onClick={() => setSelectedDocId(doc.id)}
                    >
                      {doc.original_filename}
                    </button>
                    <p className="memory-text">{doc.summary}</p>
                  </div>

                  <button
                    type="button"
                    className="reject-button"
                    onClick={() => handleDelete(doc.id)}
                  >
                    Delete
                  </button>
                </div>
              ))}
            </div>
          )}
        </section>

        <section className="panel">
          <div className="panel-header">
            <h2 className="panel-title">
              {selectedDetail
                ? selectedDetail.original_filename
                : "Document Inspector"}
            </h2>
            {selectedDetail && (
              <button
                type="button"
                className="primary-button icon-button"
                onClick={handleExportExcel}
                disabled={exporting}
              >
                <DownloadIcon size={15} />
                <span>{exporting ? "Exporting..." : "Export to Excel"}</span>
              </button>
            )}
          </div>

          {loadingDetail ? (
            <p className="empty-state">Loading extracted document data...</p>
          ) : !selectedDetail ? (
            <p className="empty-state">
              Select an uploaded document to inspect its summary, tables, and ask questions.
            </p>
          ) : (
            <div className="page-stack">
              <div>
                <h3 className="sub-heading">AI Summary</h3>
                <p className="execution-answer">{selectedDetail.summary}</p>
              </div>

              <form onSubmit={handleAsk} className="chat-input-row">
                <input
                  type="text"
                  className="text-input"
                  value={question}
                  onChange={(e) => setQuestion(e.target.value)}
                  placeholder="Ask a question grounded in this document..."
                  disabled={analyzing}
                />
                <button
                  type="submit"
                  className="primary-button"
                  disabled={analyzing || !question.trim()}
                >
                  {analyzing ? "Analyzing..." : "Ask Qwen"}
                </button>
              </form>

              {qaResult && (
                <div className="result-box">
                  <h3 className="sub-heading">Answer</h3>
                  <p className="execution-answer">{qaResult.answer}</p>
                </div>
              )}

              {selectedDetail.structured_tables?.length > 0 && (
                <div>
                  <h3 className="sub-heading">
                    Extracted Tables ({selectedDetail.structured_tables.length})
                  </h3>
                  {selectedDetail.structured_tables.slice(0, 2).map((tbl, idx) => (
                    <div key={`${tbl.name}-${idx}`} className="table-wrap bottom-gap">
                      <table className="data-table">
                        <thead>
                          <tr>
                            {tbl.headers.map((h, hIdx) => (
                              <th key={hIdx}>{h}</th>
                            ))}
                          </tr>
                        </thead>
                        <tbody>
                          {tbl.rows.slice(0, 6).map((row, rIdx) => (
                            <tr key={rIdx}>
                              {row.map((cell, cIdx) => (
                                <td key={cIdx}>{cell}</td>
                              ))}
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ))}
                </div>
              )}

              <div>
                <h3 className="sub-heading">Extracted Text Preview</h3>
                <pre className="doc-preview-box">
                  {(selectedDetail.extracted_text || "").slice(0, 2500)}
                </pre>
              </div>
            </div>
          )}
        </section>
      </div>
    </div>
  );
}
