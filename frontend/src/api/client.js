import axios from "axios";

export const API_URL = (
  import.meta.env.VITE_API_URL || "http://localhost:8000"
).trim();

export const GOOGLE_CLIENT_ID = (
  import.meta.env.VITE_GOOGLE_CLIENT_ID || ""
).trim();

export const TOKEN_STORAGE_KEY = "app_jwt";

export const api = axios.create({
  baseURL: API_URL,
  timeout: 30000,
  headers: {
    "Content-Type": "application/json",
  },
});

const LONG_REQUEST_CONFIG = { timeout: 900000 };

api.interceptors.request.use((config) => {
  const token = localStorage.getItem(TOKEN_STORAGE_KEY);
  if (token) {
    config.headers = config.headers || {};
    config.headers.Authorization = `Bearer ${token}`;
  }
  return config;
});

export function extractApiError(err, fallback = "Something went wrong.") {
  if (err?.code === "ECONNABORTED") {
    return "Request timed out. Verify the FastAPI backend and Ollama service are running.";
  }
  const detail = err?.response?.data?.detail;
  if (typeof detail === "string" && detail.trim()) {
    return detail;
  }
  if (Array.isArray(detail) && detail.length > 0) {
    return detail[0]?.msg || fallback;
  }
  return err?.message || fallback;
}

export const authApi = {
  getMe: async () => (await api.get("/auth/me")).data,
  googleLogin: async (credential) =>
    (await api.post("/auth/google", { credential })).data,
  manualLogin: async (email, password) =>
    (await api.post("/auth/login", { email, password })).data,
  manualRegister: async (name, email, password) =>
    (await api.post("/auth/register", { name, email, password })).data,
};

export const tasksApi = {
  list: async () => (await api.get("/agent/tasks")).data,
  get: async (taskId) => (await api.get(`/agent/tasks/${taskId}`)).data,
  create: async (task, conversationId = null) =>
    (
      await api.post(
        "/agent/tasks",
        {
          task,
          ...(conversationId ? { conversation_id: conversationId } : {}),
        },
        LONG_REQUEST_CONFIG
      )
    ).data,
  execute: async (taskId, maxOperations = 80, maxPages = 30) =>
    (
      await api.post(
        `/agent/tasks/${taskId}/execute`,
        {
          max_operations: maxOperations,
          max_pages: maxPages,
        },
        LONG_REQUEST_CONFIG
      )
    ).data,
  getExecution: async (taskId) =>
    (await api.get(`/agent/tasks/${taskId}/execution`)).data,
  stop: async (taskId) => (await api.post(`/agent/tasks/${taskId}/stop`)).data,
  remove: async (taskId) => (await api.delete(`/agent/tasks/${taskId}`)).data,
};

export const approvalsApi = {
  listPending: async () => (await api.get("/agent/approvals")).data,
  get: async (approvalId) =>
    (await api.get(`/agent/approvals/${approvalId}`)).data,
  approve: async (approvalId, reason = "") =>
    (
      await api.post(
        `/agent/approvals/${approvalId}/approve`,
        reason ? { reason } : {},
        LONG_REQUEST_CONFIG
      )
    ).data,
  reject: async (approvalId, reason = "") =>
    (
      await api.post(
        `/agent/approvals/${approvalId}/reject`,
        reason ? { reason } : {}
      )
    ).data,
};

export const reportsApi = {
  listAll: async () => (await api.get("/agent/reports")).data,
  listByTask: async (taskId) =>
    (await api.get(`/agent/tasks/${taskId}/reports`)).data,
  generateForTask: async (taskId) =>
    (await api.post(`/agent/tasks/${taskId}/report/excel`)).data,
  download: async (report) => {
    const response = await api.get(`/agent/reports/${report.id}/download`, {
      responseType: "blob",
    });
    const blobUrl = window.URL.createObjectURL(new Blob([response.data]));
    const link = document.createElement("a");
    link.href = blobUrl;
    link.setAttribute("download", report.filename);
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.URL.revokeObjectURL(blobUrl);
  },
  remove: async (reportId) => (await api.delete(`/agent/reports/${reportId}`)).data,
};

export const systemApi = {
  getStatus: async () => (await api.get("/agent/system-status")).data,
};

export const conversationsApi = {
  list: async () => (await api.get("/agent/conversations")).data,
  create: async () => (await api.post("/agent/conversations")).data,
  get: async (conversationId) =>
    (await api.get(`/agent/conversations/${conversationId}`)).data,
  remove: async (conversationId) =>
    (await api.delete(`/agent/conversations/${conversationId}`)).data,
  sendMessage: async (conversationId, content) =>
    (
      await api.post(
        `/agent/conversations/${conversationId}/messages`,
        { content },
        LONG_REQUEST_CONFIG
      )
    ).data,
};

export const memoriesApi = {
  list: async (category = "") =>
    (
      await api.get("/agent/memories", {
        params: category ? { category } : {},
      })
    ).data,
  create: async (memory, category = "General") =>
    (await api.post("/agent/memories", { memory, category })).data,
  update: async (memoryId, payload) =>
    (await api.patch(`/agent/memories/${memoryId}`, payload)).data,
  remove: async (memoryId) =>
    (await api.delete(`/agent/memories/${memoryId}`)).data,
};

export const searchApi = {
  search: async (query, maxResults = 6) =>
    (
      await api.get("/agent/search", {
        params: { q: query, max_results: maxResults },
      })
    ).data,
};

export const documentsApi = {
  list: async () => (await api.get("/agent/documents")).data,
  get: async (docId) => (await api.get(`/agent/documents/${docId}`)).data,
  upload: async (file) => {
    const formData = new FormData();
    formData.append("file", file);
    return (
      await api.post("/agent/documents/upload", formData, {
        ...LONG_REQUEST_CONFIG,
        headers: { "Content-Type": "multipart/form-data" },
      })
    ).data;
  },
  analyze: async (docId, question) =>
    (
      await api.post(
        `/agent/documents/${docId}/analyze`,
        { question },
        LONG_REQUEST_CONFIG
      )
    ).data,
  exportExcel: async (docId) =>
    (await api.post(`/agent/documents/${docId}/report/excel`)).data,
  remove: async (docId) =>
    (await api.delete(`/agent/documents/${docId}`)).data,
};

export const gmailApi = {
  getStatus: async () => (await api.get("/agent/gmail/status")).data,
  connect: async () => (await api.post("/agent/gmail/connect")).data,
  disconnect: async () => (await api.post("/agent/gmail/disconnect")).data,
};

export const emailsApi = {
  list: async () => (await api.get("/agent/emails")).data,
  createDraft: async (payload) =>
    (await api.post("/agent/emails/drafts", payload)).data,
  update: async (draftId, payload) =>
    (await api.patch(`/agent/emails/${draftId}`, payload)).data,
  approve: async (draftId) =>
    (await api.post(`/agent/emails/${draftId}/approve`)).data,
  discard: async (draftId) =>
    (await api.post(`/agent/emails/${draftId}/discard`)).data,
  send: async (draftId) =>
    (await api.post(`/agent/emails/${draftId}/send`)).data,
  approveAndSend: async (draftId, payload = null) =>
    (
      await api.post(
        `/agent/emails/${draftId}/approve-and-send`,
        payload ?? undefined
      )
    ).data,
  remove: async (draftId) => (await api.delete(`/agent/emails/${draftId}`)).data,
};
