# AgentX Backend

Python 3.12+ FastAPI backend for the AgentX autonomous AI operator platform. Handles authentication (Google ID Token + email/password), JWT issuance, LangGraph agent orchestration, Playwright MCP browser automation, PostgreSQL persistence, Human-in-the-Loop approvals, Excel report generation, Gmail integration, document intelligence, user memory, and conversations.

## Project Structure

```text
backend/
├── main.py                 # FastAPI app: all endpoints (auth, tasks, approvals, emails, documents, gmail, reports, search, system status)
├── database.py             # SQLAlchemy engine, User model, init_db, get_db
├── agent_models.py         # ORM models: User, Task, TaskStep, Conversation, ChatMessage, Memory, Report, TaskApproval, UploadedDocument, GmailConnection, GmailOAuthState, EmailDraft
├── agent_schemas.py        # Pydantic request/response schemas
├── mcp_service.py          # Playwright MCP stdio client, tool allowlist, validation, sanitization
├── .env                    # Environment variables (secrets)
├── pyproject.toml          # Python dependencies (managed by uv)
├── uv.lock
├── agents/
│   ├── __init__.py         # Exports planner & browser execution graphs
│   ├── planner.py          # LangGraph task decomposition planner (Qwen 2.5 7B)
│   ├── checkpointer.py     # PostgreSQL-backed LangGraph PostgresCheckpointSaver
│   └── browser_agent.py    # Autonomous execution LangGraph (planner→search→decision→approval→action→observation→verification→report→email→final)
└── services/
    ├── conversation_service.py   # Persistent chats + Qwen replies + automatic memory extraction
    ├── document_service.py       # Secure doc upload/parse/summary/Q&A/Excel export
    ├── excel_service.py          # Formatted .xlsx generation with formula-injection protection
    ├── gmail_service.py          # Gmail OAuth, encrypted tokens, draft CRUD, approval hash, send
    ├── memory_service.py         # User memory CRUD, secret filtering, relevance retrieval
    ├── report_extractor.py       # Converts observations/records to validated Excel tabular JSON
    ├── research_helper.py        # URL normalization, dedup, snapshot link extraction, per-page record extraction
    └── search_service.py         # DuckDuckGo search, URL verification, email extraction
```

## Tech Stack

- Python 3.12+
- FastAPI
- SQLAlchemy + psycopg (PostgreSQL)
- LangGraph (`StateGraph`) — agent orchestration
- langchain-ollama — Qwen 2.5 7B LLM
- Playwright MCP (`@playwright/mcp` over stdio) — browser automation
- google-auth — Google ID Token verification
- PyJWT (HS256) — application session tokens
- bcrypt — password hashing
- openpyxl — Excel `.xlsx` generation
- ddgs — DuckDuckGo web search
- cryptography (Fernet) — Gmail token encryption at rest
- pypdf, python-docx — document parsing
- python-dotenv — environment loading
- uvicorn — ASGI server

## Configuration

Create `backend/.env`:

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

## Running

```powershell
cd backend
uv sync
uv run uvicorn main:app --reload --host 127.0.0.1 --port 8000
```

API available at `http://localhost:8000` (health check at `GET /`).

## Prerequisites

- **uv** (Python package manager)
- **Python 3.12+**
- **PostgreSQL** running locally on port `5432` with database `google_login`
- **Ollama** running locally on port `11434` with model `qwen2.5:7b` (`ollama pull qwen2.5:7b`)
- **Node.js / npx** for Playwright MCP server (`@playwright/mcp`)
- **Google Cloud Console** OAuth 2.0 Web Client ID:
  - Authorized JavaScript origins: `http://localhost:5173`, `http://127.0.0.1:5173`
  - For Gmail: configure Client Secret and encryption key

## MCP Tools

Playwright MCP tools are split into two allowlists in `backend/mcp_service.py`:

**Read-only / auto-executed** (`ALLOWED_BROWSER_TOOLS`):
- `browser_navigate`, `browser_snapshot`, `browser_navigate_back`, `browser_press_key` (scroll keys only), `browser_wait_for`, `browser_find`

**Human-approval gated** (`APPROVAL_GATED_BROWSER_TOOLS`) — always require explicit user approval:
- `browser_click`, `browser_hover`, `browser_select_option`, `browser_type` (sensitive fields like passwords require approval and are redacted from stored action arguments)

Gmail is **not** an MCP tool — it uses Google OAuth 2.0 + Gmail REST API directly.

## Login Tasks

If the task text includes `username <value>`, `password <value>`, and optionally `role <your role>`, AgentX finds the login form on any website and proposes four approval steps: choose role, enter username, enter password, and click Login. Approve each on the Approvals page.

Credentials are removed from the saved task text and stored encrypted (Fernet) in the `task_credentials` table. They are decrypted only at login execution time, hydrated right before typing, and redacted from approval arguments, tool output, checkpoints, logs, and conversation messages. The key comes from `AGENTX_CREDENTIAL_KEY` (fallback: `GMAIL_ENCRYPTION_KEY`).

## Saved Login Sessions

Playwright MCP loads cookies and local storage from a saved state file when it exists:

```bash
uv run python scripts/save_login.py https://example.com
```

Log in in the opened browser window, then press Enter. State is saved to `.browser-profile/auth.json` (gitignored, contains cookies, not passwords). Rerun the script when the session expires. Override the folder with `AGENTX_BROWSER_PROFILE_DIR`.

## Key API Endpoints

### Authentication
| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /` | GET | Health check |
| `POST /auth/google` | POST | Verify Google ID token, register/login, issue JWT |
| `POST /auth/register` | POST | Register with name/email/password (bcrypt) |
| `POST /auth/login` | POST | Login with email/password |
| `GET /auth/me` | GET | Protected: return current user |

### Tasks
| Endpoint | Method | Description |
|----------|--------|-------------|
| `POST /agent/tasks` | POST | Create task + generate LangGraph plan |
| `GET /agent/tasks` | GET | List user tasks |
| `GET /agent/tasks/{id}` | GET | Get task with steps |
| `POST /agent/tasks/{id}/execute` | POST | Execute task via autonomous agent |
| `GET /agent/tasks/{id}/execution` | GET | Get execution status & telemetry |
| `POST /agent/tasks/{id}/report/excel` | POST | Generate Excel report for completed task |
| `GET /agent/tasks/{id}/reports` | GET | List reports for a task |
| `GET /agent/reports/{id}/download` | GET | Download Excel report |
| `GET /agent/reports` | GET | List all user reports |

### Human-in-the-Loop Approvals
| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /agent/approvals` | GET | List pending approvals |
| `GET /agent/approvals/{id}` | GET | Get approval detail |
| `POST /agent/approvals/{id}/approve` | POST | Approve & resume workflow |
| `POST /agent/approvals/{id}/reject` | POST | Reject paused action |

### Gmail / Email
| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /agent/gmail/status` | GET | Gmail connection status |
| `POST /agent/gmail/connect` | POST | Initiate Gmail OAuth connect |
| `GET /agent/gmail/callback` | GET | Gmail OAuth callback |
| `POST /agent/gmail/disconnect` | POST | Disconnect Gmail |
| `GET /agent/emails` | GET | List email drafts & history |
| `POST /agent/emails/drafts` | POST | Create email draft |
| `PATCH /agent/emails/{id}` | PATCH | Update email draft |
| `POST /agent/emails/{id}/approve` | POST | Approve email draft (SHA-256 hash) |
| `POST /agent/emails/{id}/discard` | POST | Discard email draft |
| `POST /agent/emails/{id}/send` | POST | Send approved email via Gmail API |
| `POST /agent/emails/{id}/approve-and-send` | POST | Approve & send in one step |

### Documents
| Endpoint | Method | Description |
|----------|--------|-------------|
| `POST /agent/documents/upload` | POST | Upload PDF/TXT/DOCX/CSV/XLSX (max 10 MB) |
| `GET /agent/documents` | GET | List user documents |
| `GET /agent/documents/{id}` | GET | Get document detail (text, tables) |
| `POST /agent/documents/{id}/analyze` | POST | Q&A grounded in document |
| `POST /agent/documents/{id}/report/excel` | POST | Export document to Excel |
| `DELETE /agent/documents/{id}` | DELETE | Delete document |

### Search
| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /agent/search?q=...` | GET | DuckDuckGo web search (verified URLs) |

### Memory
| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /agent/memories` | GET | List user memories |
| `POST /agent/memories` | POST | Save user memory |
| `PATCH /agent/memories/{id}` | PATCH | Update memory |
| `DELETE /agent/memories/{id}` | DELETE | Delete memory |

### Conversations
| Endpoint | Method | Description |
|----------|--------|-------------|
| `POST /agent/conversations` | POST | Create conversation |
| `GET /agent/conversations` | GET | List conversations |
| `GET /agent/conversations/{id}` | GET | Get conversation with messages |
| `DELETE /agent/conversations/{id}` | DELETE | Delete conversation |
| `POST /agent/conversations/{id}/messages` | POST | Send message + get Qwen reply |

### System
| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /agent/system-status` | GET | Auth method + Ollama model status |

### MCP
| Endpoint | Method | Description |
|----------|--------|-------------|
| `GET /agent/mcp/tools` | GET | List discovered Playwright MCP tools |
| `POST /agent/mcp/test-browser` | POST | Controlled browser test against example.com |

## How the Agent Works

The LangGraph execution graph in `backend/agents/browser_agent.py` runs this node sequence:

1. **planner_node** — Decompose task into subtasks (or reuse existing plan)
2. **search_node** — DuckDuckGo search for seed URLs if none provided
3. **decision_node** — Qwen decides: `call_tool`, `finish`, or `approval_required`
4. **approval_node** — Pause for human approval (LangGraph `interrupt`, persisted to PostgreSQL)
5. **action_node** — Execute Playwright MCP tool (read-only auto, interactive requires approval)
6. **observation_node** — Process results, extract records/links, handle retries & replanning
7. **verification_node** — Qwen audits evidence, produces `final_answer`
8. **report_node** — Generate verified Excel report if requested
9. **email_draft_node** — Prepare editable email drafts if requested
10. **final_node** — Finalize status and steps

Sensitive intents (passwords, purchases, logins, form submissions) are detected and always require human approval. Read-only browser tools run automatically. Interactive tools (click, type, select) pause the workflow until the user approves or rejects via the Approvals page.

## Security

- JWT secrets never logged
- Gmail OAuth tokens encrypted at rest with Fernet; never exposed to frontend or Qwen
- Email send requires SHA-256 approval hash bound to exact recipient/subject/body; edits invalidate approval
- MCP interactive tools require DB-backed user approval with 30-minute expiry
- Sensitive browser actions (passwords, payments, logins) blocked from auto-execution
- File paths validated against traversal; Excel cells sanitized against formula injection
- Documents stored in per-user isolated directories