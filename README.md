# AgentX — Autonomous AI Operator Platform

AgentX is a full-stack **agentic AI** platform that autonomously plans, browses, and executes multi-step web tasks on behalf of users. It combines **Google Sign-In / email-password authentication**, **LangGraph** orchestration, **local Ollama (Qwen 2.5 7B)** planning and verification, **Playwright MCP** browser automation, **PostgreSQL** persistence, and **Human-in-the-Loop** approvals for sensitive actions. Built with **React + Vite** (frontend) and **Python + FastAPI + SQLAlchemy** (backend).

## What It Does

- **Auth**: Sign in with Google (ID Token flow) or email/password. JWT sessions are stored in `localStorage` and expire 60 minutes after sign-in.
- **Tasks**: Submit natural-language tasks (e.g., *"Open https://example.com and prepare an Excel report"*). Qwen 2.5 7B decomposes them into ordered subtasks. You can stop a running task, re-run it, or delete it.
- **Autonomous Execution**: LangGraph agent navigates websites, captures snapshots, extracts structured records, deduplicates data, handles errors with retries and bounded replanning. When a task asks for a top/highest-paid list, records are sorted by salary before the answer and Excel report are built.
- **Live Task Detail**: My Tasks shows a sticky detail panel with live execution and verification telemetry. The panel polls the selected task every 2.5 seconds while the page is visible and refreshes when the tab returns.
- **Recovery and Status**: A blocked source that is replaced by a working source is marked as recovered. A finished task shows no active subtask and no pending subtasks, and its status (Completed, Partial, or Failed) matches the timeline and verification audit.
- **Human-in-the-Loop**: Interactive browser actions (click, type, select) and email sends require explicit user approval via a PostgreSQL-backed approval queue (30-minute expiry).
- **Excel Reports**: Generates formatted `.xlsx` workbooks from browser observations and extracted records, stored privately per user. Reports can be deleted from the Reports page and the database.
- **Gmail Integration**: OAuth 2.0 connect, encrypted token storage, editable email drafts, explicit approval hash, Gmail API send (with optional Excel attachment), and draft deletion.
- **Documents**: Upload PDF/TXT/DOCX/CSV/XLSX (max 10 MB), extract text & tables, ask questions grounded in document content, export to Excel.
- **Memory**: Long-term user preferences stored per user and retrieved during task planning.
- **Conversations**: Persistent chat threads with message history and automatic memory extraction.
- **Web Search**: DuckDuckGo search with verified, deduplicated URLs.

## Project Structure

```text
AgentX/
├── frontend/                     # React 19 + Vite
│   ├── src/
│   │   ├── App.jsx             # Shell app, session restore, dashboard polling, page router
│   │   ├── App.css             # Styling
│   │   ├── main.jsx            # GoogleOAuthProvider wrapper
│   │   ├── api/client.js       # Axios API client (Bearer token interceptor)
│   │   ├── components/         # AuthView, Icons, StatusPill, ExecutionTimeline, ResearchTelemetry, InlineEmailApproval
│   │   ├── pages/              # Overview, Assistant, Tasks, Documents, Email, Approvals, Memory, Reports, Settings
│   │   └── utils/formatStepResult.js
│   ├── .env                    # VITE_GOOGLE_CLIENT_ID, VITE_API_URL
│   ├── index.html
│   ├── package.json
│   └── vite.config.js
├── backend/                    # FastAPI + Python 3.12+
│   ├── main.py                 # FastAPI app: auth, tasks, approvals, emails, documents, gmail, reports, system status
│   ├── database.py             # SQLAlchemy engine, User model, init_db, get_db
│   ├── agent_models.py         # ORM models: User, Task, TaskStep, Conversation, ChatMessage, Memory, Report, TaskApproval, UploadedDocument, GmailConnection, GmailOAuthState, EmailDraft
│   ├── agent_schemas.py        # Pydantic request/response schemas
│   ├── mcp_service.py          # Playwright MCP stdio client, tool allowlist, validation, sanitization
│   ├── agents/
│   │   ├── __init__.py         # Exports planner & browser execution graphs
│   │   ├── planner.py          # LangGraph task decomposition planner (Qwen 2.5 7B)
│   │   ├── checkpointer.py     # PostgreSQL-backed LangGraph PostgresCheckpointSaver
│   │   └── browser_agent.py    # Autonomous execution LangGraph (planner→search→decision→approval→action→observation→verification→report→email→final)
│   ├── services/
│   │   ├── conversation_service.py   # Persistent chats + Qwen replies + memory extraction
│   │   ├── document_service.py       # Secure doc upload/parse/summary/Q&A/Excel export
│   │   ├── excel_service.py          # Formatted .xlsx generation with formula-injection protection
│   │   ├── gmail_service.py          # Gmail OAuth, encrypted tokens, draft CRUD, approval hash, send
│   │   ├── memory_service.py         # User memory CRUD, secret filtering, relevance retrieval
│   │   ├── report_extractor.py       # Converts observations/records to validated Excel tabular JSON
│   │   ├── research_helper.py        # URL normalization, dedup, snapshot link extraction, per-page record extraction
│   │   └── search_service.py         # DuckDuckGo search, URL verification, email extraction
│   ├── .env                    # GOOGLE_CLIENT_ID, DATABASE_URL, JWT_SECRET, OLLAMA settings, Gmail settings
│   ├── pyproject.toml          # Python dependencies (managed by uv)
│   └── uv.lock
```

## Tech Stack

| Layer | Technology |
|-------|------------|
| Frontend | React 19, Vite, `@react-oauth/google`, Axios |
| Backend | Python 3.12+, FastAPI, SQLAlchemy, psycopg |
| Database | PostgreSQL |
| Auth | Google ID Token (`google-auth`), bcrypt, PyJWT (HS256) |
| Agent Framework | LangGraph (`StateGraph`) |
| LLM | Local Ollama, Qwen 2.5 7B (`langchain-ollama`) |
| Browser Automation | Playwright MCP (`@playwright/mcp` over stdio) |
| Reports | openpyxl (`.xlsx`) |
| Search | `ddgs` (DuckDuckGo) |
| Encryption | Fernet (`cryptography`) |

## MCP Tools Used

Playwright MCP tools are connected via `@playwright/mcp` and split into two allowlists:

**Read-only / auto-executed** (`ALLOWED_BROWSER_TOOLS`):
- `browser_navigate`, `browser_snapshot`, `browser_navigate_back`, `browser_press_key` (scroll keys only), `browser_wait_for`, `browser_find`

**Human-approval gated** (`APPROVAL_GATED_BROWSER_TOOLS`) — always require explicit user approval:
- `browser_click`, `browser_hover`, `browser_select_option`, `browser_type` (sensitive fields like passwords require approval and are redacted from stored action arguments)

Gmail is **not** an MCP tool — it uses Google OAuth 2.0 + Gmail REST API directly.

## Login Tasks

**Option A: Credentials in the task (approved step by step)**

Write the credentials in the task, for example:

> Go to https://example.com. Username demo, password yourpassword, role student. Extract my account details.

AgentX detects the login page, then pauses at each sensitive step: select role, enter username, enter password, click Login. Approve each step on the Approvals page.

How credentials are protected: at task creation, username and password values are removed from the task text and saved as an encrypted Fernet token in the `task_credentials` table (not in the task description, steps, logs, or checkpoints). The backend decrypts them only at login execution time. Password values are also redacted from approval arguments, browser tool output, and conversation messages. The encryption key uses `AGENTX_CREDENTIAL_KEY` if set, otherwise `GMAIL_ENCRYPTION_KEY`.

**Option B: Saved login session (no password in task)**

Log in once manually and save the browser session:

```bash
cd backend
uv run python scripts/save_login.py https://example.com
```

A browser window opens. Log in normally, then press Enter in the terminal. AgentX saves cookies and local storage to `backend/.browser-profile/auth.json` and loads them in later browser tasks. Passwords are never stored. The file is gitignored; keep it private and rerun the script when the session expires.

Set `AGENTX_BROWSER_PROFILE_DIR` to use a different folder.

## Prerequisites

- **Node.js & npm**
- **uv** (Python package manager)
- **PostgreSQL** running locally (default port `5432`)
- **Ollama** running locally (default `http://localhost:11434`) with model `qwen2.5:7b`
- **Google Cloud Console** OAuth 2.0 Web Client ID:
  - Create an **OAuth 2.0 Client ID** of type **Web application**
  - Add `http://localhost:5173` (and `http://127.0.0.1:5173`) under **Authorized JavaScript origins**
  - For Gmail: also configure `GOOGLE_CLIENT_SECRET` and `GMAIL_ENCRYPTION_KEY`

## Configuration

### 1. Create the PostgreSQL Database

```sql
CREATE DATABASE google_login;
```

### 2. Update `backend/.env`

```env
GOOGLE_CLIENT_ID=your-actual-client-id.apps.googleusercontent.com
GOOGLE_CLIENT_SECRET=your-actual-client-secret
DATABASE_URL=postgresql://postgres:your_actual_password@localhost:5432/google_login
JWT_SECRET=replace-with-a-strong-random-secret
OLLAMA_BASE_URL=http://localhost:11434
OLLAMA_MODEL=qwen2.5:7b
GMAIL_REDIRECT_URI=http://localhost:8000/agent/gmail/callback
GMAIL_FRONTEND_REDIRECT_URL=http://localhost:5173
GMAIL_ENCRYPTION_KEY=your-fernet-key-base64url
```

Generate secrets:

```powershell
# JWT_SECRET
python -c "import secrets; print(secrets.token_urlsafe(32))"

# GMAIL_ENCRYPTION_KEY (Fernet)
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 3. Update `frontend/.env`

```env
VITE_GOOGLE_CLIENT_ID=your-actual-client-id.apps.googleusercontent.com
VITE_API_URL=http://localhost:8000
```

## Running the Application (Windows PowerShell)

### Terminal 1 — Start Ollama (if not already running)

```powershell
ollama serve
# In another terminal:
ollama pull qwen2.5:7b
```

### Terminal 2 — Start the FastAPI Backend

```powershell
cd backend
uv sync
uv run uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

API available at `http://localhost:8000` (health check at `GET /`).

### Terminal 3 — Start the React Frontend

```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173` in your browser.

## Key API Endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /` | GET | Health check |
| `POST /auth/google` | POST | Verify Google ID token, register/login, issue JWT |
| `POST /auth/register` | POST | Register with name/email/password (bcrypt) |
| `POST /auth/login` | POST | Login with email/password |
| `GET /auth/me` | GET | Protected: return current user |
| `POST /agent/tasks` | POST | Create task + generate LangGraph plan |
| `GET /agent/tasks` | GET | List user tasks |
| `GET /agent/tasks/{id}` | GET | Get task with steps |
| `POST /agent/tasks/{id}/execute` | POST | Execute or re-run task via autonomous agent |
| `POST /agent/tasks/{id}/stop` | POST | Stop a running task |
| `DELETE /agent/tasks/{id}` | DELETE | Delete a task and its steps, reports, and files |
| `GET /agent/tasks/{id}/execution` | GET | Get execution status/telemetry (live while running) |
| `GET /agent/approvals` | GET | List pending Human-in-the-Loop approvals |
| `POST /agent/approvals/{id}/approve` | POST | Approve paused action & resume workflow |
| `POST /agent/approvals/{id}/reject` | POST | Reject paused action |
| `POST /agent/tasks/{id}/report/excel` | POST | Generate Excel report for completed task |
| `GET /agent/reports/{id}/download` | GET | Download Excel report |
| `DELETE /agent/reports/{id}` | DELETE | Delete a report row and its `.xlsx` file |
| `POST /agent/gmail/connect` | POST | Initiate Gmail OAuth connect |
| `GET /agent/gmail/status` | GET | Gmail connection status |
| `POST /agent/emails/drafts` | POST | Create email draft |
| `DELETE /agent/emails/{id}` | DELETE | Delete an email draft |
| `POST /agent/emails/{id}/approve-and-send` | POST | Approve & send via Gmail API |
| `POST /agent/documents/upload` | POST | Upload document (PDF/TXT/DOCX/CSV/XLSX) |
| `GET /agent/documents` | GET | List user documents |
| `POST /agent/search` | POST | DuckDuckGo web search |
| `GET /agent/system-status` | GET | Auth method + Ollama model status |
| `POST /agent/conversations` | POST | Create conversation |
| `POST /agent/conversations/{id}/messages` | POST | Send message + get Qwen reply |
| `GET /agent/memories` | GET | List user memories |
| `POST /agent/memories` | POST | Save user memory |

## How It Works (End-to-End)

1. **Auth**: User signs in via Google ID Token or email/password. Backend verifies, creates/links user in PostgreSQL, issues HS256 JWT.
2. **Plan**: User submits a task → LangGraph planner (`understand_task` → `generate_plan`) uses Qwen 2.5 7B to decompose into subtasks with browser/excel/approval flags.
3. **Execute**: LangGraph execution graph runs: DuckDuckGo search (if needed) → Playwright MCP navigation/snapshot → Qwen decides next tool → read-only tools run automatically, interactive tools pause for HITL approval → records extracted and deduplicated → retries and bounded replanning on failure.
4. **Verify**: Verification node audits evidence, source URLs, and duplicates; produces an honest `final_answer` (completed/partial/failed). A failed source that is replaced by a working source counts as recovered and does not downgrade a complete result to partial.
5. **Output**: Optional Excel report generated and verified readable; optional email drafts prepared for user approval. A finished task clears the active subtask and resolves all pending subtasks.
6. **Resume**: Approved actions resume the paused LangGraph checkpoint from PostgreSQL without repeating completed steps.

## Security

- JWT secrets never logged; tokens stored only in frontend `localStorage`
- Gmail OAuth tokens encrypted at rest with Fernet; never sent to frontend or Qwen
- Email send requires SHA-256 approval hash bound to exact recipient/subject/body; edits invalidate approval
- Playwright MCP interactive tools require explicit DB-backed user approval (30-minute expiry)
- Sensitive browser actions (passwords, purchases, logins) are detected and blocked from auto-execution
- File paths validated against traversal; Excel cells sanitized against formula injection
- Documents stored in per-user isolated directories