# AgentX Frontend

React 19 + Vite frontend for the AgentX autonomous AI operator platform. Provides authentication (Google Sign-In + email/password), a dashboard, task submission and monitoring, human-in-the-loop approvals, document management, Gmail email composer, persistent memory, and settings.

## Project Structure

```text
frontend/
├── index.html
├── package.json
├── vite.config.js
├── .env
├── src/
│   ├── main.jsx              # App entry; GoogleOAuthProvider wrapper
│   ├── App.jsx               # Shell app: session restore, dashboard polling, nav router
│   ├── App.css               # Styling
│   ├── api/client.js         # Axios client with Bearer token interceptor; all API method groups
│   ├── components/
│   │   ├── AuthView.jsx      # Login/register form + Google Sign-In button
│   │   ├── Icons.jsx         # SVG icon set
│   │   ├── StatusPill.jsx    # Colored status badges
│   │   ├── ExecutionTimeline.jsx   # Task execution timeline visualization
│   │   ├── ResearchTelemetry.jsx   # Execution metrics & telemetry
│   │   └── InlineEmailApproval.jsx # Editable email draft card (approve & send)
│   ├── pages/
│   │   ├── OverviewPage.jsx          # Dashboard stats, recent tasks & reports
│   │   ├── AssistantPage.jsx         # Chat + task submission with budget presets
│   │   ├── TasksPage.jsx             # Task list & detail view
│   │   ├── DocumentsPage.jsx         # Document upload, Q&A, Excel export
│   │   ├── EmailPage.jsx             # Gmail connect, draft editor, send history
│   │   ├── ApprovalsPage.jsx         # Pending approval queue + decisions
│   │   ├── MemoryPage.jsx            # User memory CRUD with categories
│   │   ├── ReportsPage.jsx           # Excel report list & download
│   │   └── SettingsPage.jsx          # User profile & Ollama status
│   └── utils/formatStepResult.js     # Cleans Playwright MCP logs for timeline display
```

## Tech Stack

- React 19
- Vite
- `@react-oauth/google` — Google Sign-In (ID Token flow)
- Axios — HTTP client with automatic `Bearer` token injection from `localStorage`

## Configuration

Create `frontend/.env`:

```env
VITE_GOOGLE_CLIENT_ID=your-actual-client-id.apps.googleusercontent.com
VITE_API_URL=http://localhost:8000
```

| Variable | Description |
|----------|-------------|
| `VITE_GOOGLE_CLIENT_ID` | Google OAuth 2.0 Web Client ID (must match `backend/.env`) |
| `VITE_API_URL` | FastAPI backend base URL (default `http://localhost:8000`) |

## Running

```powershell
cd frontend
npm install
npm run dev
```

Open `http://localhost:5173` in your browser.

## Key Files

| File | Purpose |
|------|---------|
| `src/main.jsx` | Bootstraps React app inside `GoogleOAuthProvider` |
| `src/App.jsx` | Shell: restores JWT session via `GET /auth/me`, polls dashboard every 2.5s, routes pages |
| `src/api/client.js` | Axios instance + all API wrappers (`authApi`, `tasksApi`, `approvalsApi`, `reportsApi`, `gmailApi`, `emailsApi`, `documentsApi`, `memoriesApi`, `conversationsApi`, `searchApi`, `systemApi`) |
| `src/components/AuthView.jsx` | Sign in / register + Google Sign-In button |
| `src/pages/AssistantPage.jsx` | Task submission, live execution polling, plan/timeline/result view |
| `src/pages/ApprovalsPage.jsx` | Approve/reject pending browser actions & email drafts |
| `src/pages/EmailPage.jsx` | Gmail OAuth connect, draft CRUD, send approved emails |

## Authentication Flow

1. User signs in via Google (ID Token) or email/password.
2. Backend returns a JWT access token stored in `localStorage` under key `app_jwt`.
3. Axios request interceptor attaches `Authorization: Bearer <token>` to every API call.
4. On app mount, `GET /auth/me` restores the session; on 401, session is cleared and user returns to login.

## Pages

- **Overview** — Task stats (total, completed, running, awaiting approval), recent tasks, recent reports.
- **AI Assistant** — Persistent chat sidebar + task submission form with budget presets (min/auto/max), live execution polling.
- **My Tasks** — Task table, detail view with plan steps, execution timeline, Excel report generation, inline email approval.
- **Documents** — Upload PDF/TXT/DOCX/CSV/XLSX, AI summary, grounded Q&A, table inspection, Excel export.
- **Email** — Gmail connect/disconnect, draft list with filters, draft editor, approve & send, send history.
- **Approvals** — Pending browser-action approvals + decisions, pending email drafts.
- **Memory** — Add/edit/delete user preferences with categories (Preferences, Work, Learning, Projects, General).
- **Reports** — Excel report list with dimensions and download buttons.
- **Settings** — User profile and local AI runtime (Ollama) status.

## Requirements

- Node.js & npm
- Backend running at `VITE_API_URL`
- Valid `VITE_GOOGLE_CLIENT_ID` configured in Google Cloud Console with `http://localhost:5173` as an authorized JavaScript origin