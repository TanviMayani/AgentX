"""
FastAPI application for Google Sign-In (ID Token flow) with PostgreSQL and JWTs.

Endpoints:
- GET /              : Health check
- POST /auth/google  : Verify Google ID token, register/login user, issue app JWT
- POST /auth/register: Register user with name, email, and hashed password, issue app JWT
- POST /auth/login   : Authenticate user with email and password, issue app JWT
- GET /auth/me       : Return the currently authenticated user using Bearer JWT
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import logging
import os
import re

import bcrypt
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, File, HTTPException, Query, UploadFile, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from urllib.parse import quote
from google.auth.transport import requests as google_requests
from google.oauth2 import id_token
import jwt
from pydantic import BaseModel
import requests as http_requests
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, joinedload

from agent_models import EmailDraft, Report, Task, TaskApproval, TaskCredential, TaskStep
from agent_schemas import (
    ApprovalActionResponse,
    ApprovalDecisionRequest,
    ChatMessageResponse,
    ConversationDetailResponse,
    ConversationSummaryResponse,
    CreateTaskRequest,
    DocumentAnalyzeRequest,
    DocumentAnalyzeResponse,
    DocumentDetailResponse,
    DocumentSummaryResponse,
    EmailDraftCreateRequest,
    EmailDraftResponse,
    EmailDraftUpdateRequest,
    ExecuteTaskRequest,
    GmailConnectResponse,
    GmailStatusResponse,
    MCPBrowserTestResponse,
    MCPToolsResponse,
    MemoryCreateRequest,
    MemoryResponse,
    MemoryUpdateRequest,
    ReportListItemResponse,
    ReportResponse,
    SendMessageRequest,
    SendMessageResponse,
    SystemStatusResponse,
    TaskApprovalResponse,
    TaskExecutionResponse,
    TaskResponse,
    TaskStepResponse,
)
from agents.checkpointer import (
    LangGraphCheckpoint,
    LangGraphCheckpointBlob,
    LangGraphCheckpointWrite,
)
from agents.browser_agent import (
    DEFAULT_MAX_OPERATIONS,
    clear_task_cancel,
    get_task_thread_id,
    postgres_checkpointer,
    request_task_cancel,
    resume_browser_execution,
    run_browser_execution,
)
from services.research_helper import (
    DEFAULT_MAX_PAGES,
    is_raw_browser_dump,
    summarize_browser_output,
)
from agents.planner import OLLAMA_BASE_URL, OLLAMA_MODEL, run_task_planner
from database import DATABASE_URL, SessionLocal, User, get_db, init_db
from mcp_service import (
    list_playwright_mcp_tools,
    run_controlled_browser_test,
    sanitize_arguments_for_storage,
)
from services.conversation_service import (
    create_conversation,
    delete_conversation,
    get_conversation,
    get_ordered_messages,
    get_recent_conversation_context,
    list_conversations,
    send_message_and_generate_reply,
)
from services.credential_service import (
    encrypt_credentials,
    extract_and_redact_task_credentials,
)
from services.excel_service import generate_excel_report, resolve_report_file_path
from services.document_service import (
    MAX_UPLOAD_SIZE_BYTES,
    answer_document_question,
    delete_user_document,
    export_document_to_excel,
    get_user_document,
    list_user_documents,
    upload_and_process_document,
)
from services.gmail_service import (
    _get_gmail_oauth_settings,
    approve_and_send_email_draft,
    approve_email_draft,
    build_gmail_auth_url,
    complete_gmail_oauth_callback,
    create_email_draft,
    delete_email_draft,
    disconnect_gmail,
    get_gmail_status,
    list_user_email_drafts,
    send_approved_email,
    serialize_email_draft,
    discard_email_draft,
    update_email_draft,
)
from services.memory_service import (
    delete_memory,
    list_memories,
    retrieve_relevant_memories,
    save_memory,
    update_memory,
)
from services.report_extractor import extract_structured_report_data
from services.search_service import search_web_results

# Load environment variables from backend/.env.
load_dotenv()

# Configure clean logging without exposing secrets or raw tokens.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("google-login-api")

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "").strip()
JWT_SECRET = os.getenv("JWT_SECRET", "").strip()
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_MINUTES = 60

VALID_GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")

security = HTTPBearer(auto_error=False)

# Task IDs with an execution request in progress in this backend process.
ACTIVE_EXECUTION_TASKS: set[int] = set()


class GoogleAuthRequest(BaseModel):
    """Request payload containing the Google ID token returned by GIS."""

    credential: str


class ManualRegisterRequest(BaseModel):
    """Request payload for registering a user with name, email, and password."""

    name: str
    email: str
    password: str


class ManualLoginRequest(BaseModel):
    """Request payload for logging in with email and password."""

    email: str
    password: str


EMAIL_REGEX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _hash_password(password: str) -> str:
    """Hash a password securely using bcrypt."""
    password_bytes = password.encode("utf-8")
    if len(password_bytes) > 72:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be 72 bytes or fewer.",
        )
    return bcrypt.hashpw(password_bytes, bcrypt.gensalt()).decode("utf-8")


def _verify_password(password: str, password_hash: str) -> bool:
    """Verify a plain password against a stored bcrypt hash."""
    password_bytes = password.encode("utf-8")
    if len(password_bytes) > 72:
        return False
    return bcrypt.checkpw(password_bytes, password_hash.encode("utf-8"))


def _ensure_jwt_config() -> None:
    """Verify JWT_SECRET is configured."""
    if not JWT_SECRET:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server JWT_SECRET is not configured.",
        )


def _ensure_google_config() -> None:
    """Verify GOOGLE_CLIENT_ID is configured."""
    if not GOOGLE_CLIENT_ID:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server GOOGLE_CLIENT_ID is not configured.",
        )


def _create_access_token(user: User) -> str:
    """Create a signed JWT representing an authenticated user session."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "name": user.name,
        "iat": now,
        "exp": now + timedelta(minutes=JWT_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _issue_auth_response(user: User) -> dict:
    """Build the standard JWT + user payload returned by auth endpoints."""
    return {
        "access_token": _create_access_token(user),
        "token_type": "bearer",
        "user": {
            "id": user.id,
            "name": user.name,
            "email": user.email,
        },
    }


def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    db: Session = Depends(get_db),
) -> User:
    """Validate the Bearer JWT and load the matching user from PostgreSQL."""
    _ensure_jwt_config()

    if credentials is None or credentials.scheme.lower() != "bearer":
        logger.warning("Protected endpoint called without Bearer token.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token.",
        )

    try:
        payload = jwt.decode(
            credentials.credentials,
            JWT_SECRET,
            algorithms=[JWT_ALGORITHM],
        )
    except jwt.ExpiredSignatureError:
        logger.info("Rejected expired application JWT.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session expired. Please sign in again.",
        )
    except jwt.InvalidTokenError:
        logger.warning("Rejected invalid application JWT.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authentication token.",
        )

    subject = payload.get("sub")
    if not subject:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload.",
        )

    try:
        user_id = int(subject)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token subject.",
        )

    try:
        user = db.query(User).filter(User.id == user_id).first()
    except SQLAlchemyError:
        logger.exception("Database error while looking up authenticated user.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while verifying user session.",
        )

    if user is None:
        logger.warning("JWT referenced non-existent user id=%s", user_id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User account not found.",
        )

    return user


class _SuppressProbeAccessLogsFilter(logging.Filter):
    """Hide repetitive external scanner probes (/health, /v1/models) from console logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return '"GET /v1/models ' not in msg and '"GET /health ' not in msg


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Run startup checks and ensure database tables exist."""
    logger.info("Starting Google Login API...")

    if not GOOGLE_CLIENT_ID or GOOGLE_CLIENT_ID.startswith("your-google-client-id"):
        logger.warning(
            "GOOGLE_CLIENT_ID is still a placeholder. Update backend/.env before testing Google login."
        )
    if not JWT_SECRET or JWT_SECRET.startswith("replace-with"):
        logger.warning(
            "JWT_SECRET is still a placeholder. Update backend/.env with a strong random secret."
        )
    if "your_postgres_password" in DATABASE_URL:
        logger.warning(
            "DATABASE_URL appears to contain a placeholder password. Update backend/.env with your PostgreSQL credentials."
        )

    logger.info(
        "Environment check - DATABASE_URL: %s, JWT_SECRET: %s, GOOGLE_CLIENT_ID: %s, OLLAMA_BASE_URL: %s, OLLAMA_MODEL: %s",
        "configured" if DATABASE_URL else "missing",
        "configured" if JWT_SECRET else "missing",
        "configured" if GOOGLE_CLIENT_ID else "missing",
        OLLAMA_BASE_URL or "missing",
        OLLAMA_MODEL or "missing",
    )

    try:
        init_db()
        logger.info("Database connection verified and tables are ready.")
        db = SessionLocal()
        try:
            orphaned = (
                db.query(Task)
                .filter(Task.status.in_(["running", "planning"]))
                .all()
            )
            if orphaned:
                for orphan_task in orphaned:
                    orphan_task.status = "failed"
                db.commit()
                logger.warning(
                    "Recovered %d orphaned running/planning task(s) from prior session.",
                    len(orphaned),
                )
        finally:
            db.close()
    except SQLAlchemyError as exc:
        # Log the error type without exposing connection string credentials.
        logger.error(
            "Could not initialize PostgreSQL tables (%s). Check DATABASE_URL in backend/.env and ensure PostgreSQL is running.",
            type(exc).__name__,
        )

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _SuppressProbeAccessLogsFilter) for f in access_logger.filters):
        access_logger.addFilter(_SuppressProbeAccessLogsFilter())

    yield
    logger.info("Shutting down Google Login API.")


app = FastAPI(title="Google Login API", lifespan=lifespan)

# Allow requests from the React Vite dev server.
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        "http://localhost:4173",
        "http://127.0.0.1:4173",
        "http://localhost:5174",
        "http://127.0.0.1:5174",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
@app.get("/health")
def health_check():
    """Simple health check endpoint."""
    return {"status": "ok", "message": "Google Login API is running"}


@app.post("/auth/google")
def authenticate_with_google(
    body: GoogleAuthRequest,
    db: Session = Depends(get_db),
):
    """
    Verify a Google ID token, register new users in PostgreSQL,
    and return an application JWT along with user details.
    """
    _ensure_jwt_config()
    _ensure_google_config()

    if not body.credential:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google credential token is required.",
        )

    try:
        # Verifies token signature, audience (GOOGLE_CLIENT_ID), and expiry.
        id_info = id_token.verify_oauth2_token(
            body.credential,
            google_requests.Request(),
            GOOGLE_CLIENT_ID,
        )

        # Explicitly verify the token issuer matches Google Accounts.
        if id_info.get("iss") not in VALID_GOOGLE_ISSUERS:
            raise ValueError("Invalid Google token issuer.")
    except ValueError as exc:
        logger.warning("Google ID token verification failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired Google ID token.",
        )
    except Exception:
        logger.exception("Unexpected error during Google ID token verification.")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not verify token with Google.",
        )

    # Require a verified email address from Google.
    if not id_info.get("email_verified"):
        logger.warning("Rejected Google account with unverified email.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Google email address is not verified.",
        )

    google_id = id_info.get("sub")
    raw_email = id_info.get("email")
    email = raw_email.strip().lower() if raw_email else ""
    name = id_info.get("name") or (email.split("@")[0] if email else "Google User")

    if not google_id or not email:
        logger.warning("Google ID token missing required 'sub' or 'email' claims.")
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Google account information is incomplete.",
        )

    try:
        user = db.query(User).filter(User.google_id == google_id).first()

        if user is None:
            # Handle the case where an account with the same email already exists.
            user = db.query(User).filter(User.email == email).first()
            if user is not None:
                user.google_id = google_id
                user.name = name
                db.commit()
                db.refresh(user)
                logger.info("Linked existing user id=%s to Google account.", user.id)
            else:
                user = User(google_id=google_id, email=email, name=name)
                db.add(user)
                db.commit()
                db.refresh(user)
                logger.info("Registered new user id=%s via Google Sign-In.", user.id)
        else:
            # Keep stored name in sync if the user updated it on Google.
            if user.name != name:
                user.name = name
                db.commit()
                db.refresh(user)
            logger.info("Authenticated existing user id=%s via Google Sign-In.", user.id)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database error during Google login (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving user. Check PostgreSQL configuration.",
        )

    return _issue_auth_response(user)


@app.post("/auth/register")
def register_with_password(
    body: ManualRegisterRequest,
    db: Session = Depends(get_db),
):
    """
    Register a new user with name, email, and password (stored as a bcrypt hash),
    and return an application JWT along with user details.
    """
    _ensure_jwt_config()

    name = body.name.strip()
    email = body.email.strip().lower()
    password = body.password

    if not name:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Name is required.",
        )
    if not email or not EMAIL_REGEX.match(email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please enter a valid email address.",
        )
    if len(password) < 6:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password must be at least 6 characters long.",
        )

    password_hash = _hash_password(password)

    try:
        existing_user = db.query(User).filter(User.email == email).first()
        if existing_user is not None:
            if existing_user.password_hash is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="This email is registered with Google. Please sign in with Google.",
                )
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="An account with this email already exists. Please sign in.",
            )

        user = User(
            google_id=None,
            email=email,
            name=name,
            password_hash=password_hash,
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        logger.info("Registered new user id=%s via email/password.", user.id)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database error during registration (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving user. Check PostgreSQL configuration.",
        )

    return _issue_auth_response(user)


@app.post("/auth/login")
def login_with_password(
    body: ManualLoginRequest,
    db: Session = Depends(get_db),
):
    """
    Authenticate an existing user with email and password,
    and return an application JWT along with user details.
    """
    _ensure_jwt_config()

    email = body.email.strip().lower()
    password = body.password

    if not email or not EMAIL_REGEX.match(email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please enter a valid email address.",
        )
    if not password:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Password is required.",
        )

    try:
        user = db.query(User).filter(User.email == email).first()
    except SQLAlchemyError as exc:
        logger.error("Database error during login (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while looking up user.",
        )

    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    if user.password_hash is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This account uses Google Sign-In. Please click Sign in with Google.",
        )

    if not _verify_password(password, user.password_hash):
        logger.warning("Failed password login attempt for user id=%s.", user.id)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    logger.info("Authenticated existing user id=%s via email/password.", user.id)
    return _issue_auth_response(user)


@app.get("/auth/me")
def read_current_user(current_user: User = Depends(get_current_user)):
    """Protected endpoint returning the authenticated user's profile."""
    return {
        "id": current_user.id,
        "name": current_user.name,
        "email": current_user.email,
    }


def _live_task_plan(task: Task) -> list[TaskStepResponse] | None:
    """Return the latest live subtask plan from the checkpoint while a task runs."""
    if task.status != "running":
        return None
    try:
        ckpt = postgres_checkpointer.get_tuple(
            {"configurable": {"thread_id": get_task_thread_id(task.id)}}
        )
    except Exception:
        return None
    if not ckpt or not isinstance(ckpt.checkpoint, dict):
        return None
    state = ckpt.checkpoint.get("channel_values") or {}
    # Show the real executed steps (same list that becomes the final plan) so the
    # progress count matches what was actually done, not only high-level subtasks.
    executed = list(state.get("executed_steps") or [])
    source_steps = executed or list(state.get("subtasks") or [])
    if not source_steps:
        return None
    live_steps: list[TaskStepResponse] = []
    for idx, st in enumerate(source_steps):
        if not isinstance(st, dict):
            continue
        live_steps.append(
            TaskStepResponse(
                id=-(idx + 1),
                step_number=int(st.get("step_number") or (idx + 1)),
                description=str(st.get("description") or ""),
                status=str(st.get("status") or "pending"),
                result=str(st.get("result") or "") or None,
                created_at=task.updated_at,
            )
        )
    return live_steps or None


def _serialize_task(task: Task) -> TaskResponse:
    """Convert a Task ORM instance and its ordered steps into a TaskResponse."""
    ordered_steps = sorted(task.steps, key=lambda step: step.step_number)
    live_plan = _live_task_plan(task)
    plan = (
        live_plan
        if live_plan
        else [TaskStepResponse.model_validate(step) for step in ordered_steps]
    )
    return TaskResponse(
        id=task.id,
        user_id=task.user_id,
        task_description=task.task_description,
        status=task.status,
        created_at=task.created_at,
        updated_at=task.updated_at,
        plan=plan,
    )


@app.post(
    "/agent/tasks",
    response_model=TaskResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_agent_task(
    body: CreateTaskRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Submit a task, generate a structured plan via LangGraph + Ollama, and save to PostgreSQL."""
    raw_task_text = body.task.strip()
    if not raw_task_text:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Task description cannot be empty.",
        )

    task_creds, task_text = extract_and_redact_task_credentials(raw_task_text)
    encrypted_creds: str | None = None
    if task_creds:
        try:
            encrypted_creds = encrypt_credentials(task_creds)
        except RuntimeError as exc:
            logger.error("Credential encryption is not configured for task creation.")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=str(exc),
            )

    logger.info("Task received from user_id=%s.", current_user.id)

    conversation_context: list[dict[str, str]] = []
    if body.conversation_id is not None:
        conversation = get_conversation(db, current_user.id, body.conversation_id)
        if not conversation:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Conversation not found.",
            )
        conversation_context = get_recent_conversation_context(
            db, current_user.id, body.conversation_id, limit=6
        )

    user_memories = retrieve_relevant_memories(
        db, current_user.id, task_text, limit=5
    )

    try:
        db_task = Task(
            user_id=current_user.id,
            task_description=task_text,
            status="planning",
        )
        db.add(db_task)
        db.flush()
        if encrypted_creds:
            db.add(
                TaskCredential(
                    task_id=db_task.id,
                    user_id=current_user.id,
                    encrypted_payload=encrypted_creds,
                )
            )
        db.commit()
        db.refresh(db_task)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database error creating task (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while creating task.",
        )

    try:
        plan_result = run_task_planner(
            task_text,
            user_memories=user_memories,
            conversation_context=conversation_context,
        )
        planned_steps = plan_result.get("plan_steps", [])
        if not planned_steps:
            raise ValueError("Planner returned an empty step list.")
    except RuntimeError as exc:
        logger.error("Agent planner configuration error: %s", exc)
        try:
            db_task.status = "failed"
            db.commit()
        except SQLAlchemyError:
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
    except Exception as exc:
        logger.error(
            "LangGraph planning failed for task_id=%s (%s: %s).",
            db_task.id,
            type(exc).__name__,
            exc,
        )
        try:
            db_task.status = "failed"
            db.commit()
        except SQLAlchemyError:
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to generate task plan with local Ollama model.",
        )

    try:
        for step in planned_steps:
            db.add(
                TaskStep(
                    task_id=db_task.id,
                    step_number=step["step_number"],
                    description=step["description"],
                    status="pending",
                )
            )
        db_task.status = "planned"
        db.commit()
        db.refresh(db_task)
        logger.info(
            "Database records saved for task_id=%s (%d steps).",
            db_task.id,
            len(planned_steps),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error(
            "Database error saving plan steps for task_id=%s (%s).",
            db_task.id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving generated plan steps.",
        )

    return _serialize_task(db_task)


@app.get("/agent/tasks", response_model=list[TaskResponse])
def list_agent_tasks(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return all AgentX tasks belonging to the authenticated user."""
    try:
        tasks = (
            db.query(Task)
            .options(joinedload(Task.steps))
            .filter(Task.user_id == current_user.id)
            .order_by(Task.created_at.desc(), Task.id.desc())
            .all()
        )
    except SQLAlchemyError as exc:
        logger.error("Database error listing tasks (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading tasks.",
        )

    return [_serialize_task(task) for task in tasks]


@app.get("/agent/tasks/{task_id}", response_model=TaskResponse)
def get_agent_task(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return one AgentX task and its steps if owned by the authenticated user."""
    try:
        task = (
            db.query(Task)
            .options(joinedload(Task.steps))
            .filter(Task.id == task_id, Task.user_id == current_user.id)
            .first()
        )
    except SQLAlchemyError as exc:
        logger.error(
            "Database error fetching task_id=%s (%s).",
            task_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading task.",
        )

    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        )

    return _serialize_task(task)


@app.delete("/agent/tasks/{task_id}")
def delete_agent_task(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a user-owned task with its steps, approvals, reports, and checkpoints."""
    try:
        task = (
            db.query(Task)
            .options(
                joinedload(Task.steps),
                joinedload(Task.reports),
                joinedload(Task.approvals),
            )
            .filter(Task.id == task_id, Task.user_id == current_user.id)
            .first()
        )
    except SQLAlchemyError as exc:
        logger.error(
            "Database error loading task_id=%s for delete (%s).",
            task_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading task.",
        )

    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        )

    if task.id in ACTIVE_EXECUTION_TASKS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task is running. Stop it before deleting.",
        )

    report_paths = []
    for report in task.reports:
        try:
            report_paths.append(resolve_report_file_path(current_user.id, report.relative_path))
        except ValueError:
            continue

    thread_id = get_task_thread_id(task.id)
    try:
        # Email drafts stay in history; only their link to the deleted task is cleared.
        db.query(EmailDraft).filter(
            EmailDraft.task_id == task.id,
            EmailDraft.user_id == current_user.id,
        ).update({EmailDraft.task_id: None}, synchronize_session=False)

        # Remove saved LangGraph checkpoints for this task thread.
        db.query(LangGraphCheckpointWrite).filter(
            LangGraphCheckpointWrite.thread_id == thread_id
        ).delete(synchronize_session=False)
        db.query(LangGraphCheckpointBlob).filter(
            LangGraphCheckpointBlob.thread_id == thread_id
        ).delete(synchronize_session=False)
        db.query(LangGraphCheckpoint).filter(
            LangGraphCheckpoint.thread_id == thread_id
        ).delete(synchronize_session=False)
        db.query(TaskCredential).filter(
            TaskCredential.task_id == task.id,
            TaskCredential.user_id == current_user.id,
        ).delete(synchronize_session=False)

        db.delete(task)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error(
            "Database error deleting task_id=%s (%s).",
            task_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while deleting task.",
        )

    for path in report_paths:
        try:
            if path.is_file():
                path.unlink()
        except OSError:
            pass

    clear_task_cancel(task_id)
    logger.info("Deleted task_id=%s for user_id=%s.", task_id, current_user.id)
    return {"deleted": True, "task_id": task_id}


@app.get("/agent/mcp/tools", response_model=MCPToolsResponse)
def get_mcp_tools(current_user: User = Depends(get_current_user)):
    """Connect to Playwright MCP and return the discovered browser tools."""
    logger.info("MCP tool discovery requested by user_id=%s.", current_user.id)
    try:
        return list_playwright_mcp_tools()
    except FileNotFoundError as exc:
        logger.error("MCP server launch failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
    except TimeoutError:
        logger.error("Timed out waiting for Playwright MCP tool discovery.")
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Timed out while connecting to Playwright MCP server.",
        )
    except Exception as exc:
        logger.error("MCP tool discovery failed (%s: %s).", type(exc).__name__, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to connect to Playwright MCP server.",
        )


@app.post("/agent/mcp/test-browser", response_model=MCPBrowserTestResponse)
def test_mcp_browser(current_user: User = Depends(get_current_user)):
    """Run a controlled Playwright MCP navigation test to https://example.com."""
    logger.info("Controlled MCP browser test requested by user_id=%s.", current_user.id)
    try:
        return run_controlled_browser_test()
    except FileNotFoundError as exc:
        logger.error("MCP browser test launch failed: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
    except TimeoutError:
        logger.error("Timed out during controlled MCP browser test.")
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Timed out during Playwright MCP browser test.",
        )
    except Exception as exc:
        logger.error("MCP browser test failed (%s: %s).", type(exc).__name__, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Playwright MCP browser test failed.",
        )


APPROVAL_EXPIRY_MINUTES = 30


def _expire_approval_if_needed(
    approval: TaskApproval,
    task: Task | None = None,
    now: datetime | None = None,
) -> bool:
    """Mark a pending approval (and paused task) expired if past its deadline."""
    current_time = now or datetime.now(timezone.utc)
    if approval.status == "pending" and current_time >= approval.expires_at:
        approval.status = "expired"
        approval.decided_at = current_time
        approval.decision_reason = (
            f"Approval request expired after {APPROVAL_EXPIRY_MINUTES} minutes."
        )
        if task is not None and task.status == "approval_required":
            task.status = "expired"
        return True
    return False


def _build_execution_response(
    task: Task,
    operations_used: int | None = None,
    max_operations: int = DEFAULT_MAX_OPERATIONS,
    max_pages: int = DEFAULT_MAX_PAGES,
    verified: bool | None = None,
    final_answer: str | None = None,
    approval_reason: str | None = None,
    pending_approval: TaskApproval | None = None,
    execution_result: dict | None = None,
) -> TaskExecutionResponse:
    """Build a TaskExecutionResponse from a Task ORM object and optional run metadata."""
    ordered_steps = sorted(task.steps, key=lambda step: step.step_number)
    if operations_used is None:
        operations_used = sum(
            1
            for step in ordered_steps
            if step.result is not None
            and (
                step.description.startswith("Navigate to ")
                or step.description.startswith("Run browser_")
            )
        )

    last_step_result = ordered_steps[-1].result if ordered_steps else ""
    resolved_final_answer = (
        final_answer if final_answer is not None else (last_step_result or "")
    )
    resolved_verified = (
        verified if verified is not None else (task.status == "completed")
    )
    resolved_approval_reason = approval_reason
    if resolved_approval_reason is None and task.status == "approval_required":
        resolved_approval_reason = resolved_final_answer

    resolved_pending_approval = pending_approval
    if resolved_pending_approval is None:
        for candidate in getattr(task, "approvals", []) or []:
            if candidate.status == "pending":
                resolved_pending_approval = candidate
                break

    ordered_reports = sorted(
        getattr(task, "reports", []) or [],
        key=lambda r: r.created_at,
        reverse=True,
    )
    latest_report_filename: str | None = None
    for report in ordered_reports:
        try:
            report_path = resolve_report_file_path(task.user_id, report.relative_path)
            if report_path.exists() and report_path.is_file():
                latest_report_filename = report.filename
                break
        except ValueError:
            continue

    state_source = execution_result
    if state_source is None:
        try:
            ckpt = postgres_checkpointer.get_tuple(
                {"configurable": {"thread_id": get_task_thread_id(task.id)}}
            )
            if ckpt and isinstance(ckpt.checkpoint, dict):
                state_source = ckpt.checkpoint.get("channel_values") or {}
        except Exception:
            state_source = {}
    state_source = state_source or {}

    checkpoint_answer = state_source.get("final_answer")
    if final_answer in (None, "") and isinstance(checkpoint_answer, str) and checkpoint_answer.strip():
        resolved_final_answer = checkpoint_answer.strip()
    if resolved_final_answer and is_raw_browser_dump(resolved_final_answer):
        cleaned_summary = summarize_browser_output(resolved_final_answer)
        status_label = (task.status or "unknown").replace("_", " ")
        if cleaned_summary:
            resolved_final_answer = (
                f"Task ended with status: {status_label}.\n"
                "The AI summary was not generated for this run. "
                f"Here is a short page summary instead.\n\n{cleaned_summary}"
            )
        else:
            resolved_final_answer = (
                f"Task ended with status: {status_label}. "
                "The AI summary was not generated for this run."
            )

    pages_visited = list(state_source.get("pages_visited") or [])
    if not pages_visited:
        for step in ordered_steps:
            if step.status == "completed" and step.description.startswith("Navigate to "):
                url_part = step.description.removeprefix("Navigate to ").strip()
                if url_part and url_part not in pages_visited:
                    pages_visited.append(url_part)

    current_url = state_source.get("current_url") or (
        pages_visited[-1] if pages_visited else None
    )
    extracted_records = list(state_source.get("extracted_records") or [])
    search_results = list(state_source.get("search_results") or [])
    task_email_drafts = sorted(
        getattr(task, "email_drafts", []) or [],
        key=lambda d: (d.created_at, d.id),
        reverse=True,
    )
    if task_email_drafts:
        generated_email_drafts = [
            serialize_email_draft(d, attachment_filename=latest_report_filename)
            for d in task_email_drafts
        ]
    else:
        generated_email_drafts = list(state_source.get("generated_email_drafts") or [])
    recovery_events = list(state_source.get("recovery_events") or [])
    limit_reached_reason = state_source.get("limit_reached_reason")
    resolved_max_pages = state_source.get("max_pages") or max_pages

    current_subtask = state_source.get("current_subtask")
    completed_subtasks = list(state_source.get("completed_subtasks") or [])
    pending_subtasks = list(state_source.get("pending_subtasks") or [])
    failed_subtasks = list(state_source.get("failed_subtasks") or [])
    current_action = state_source.get("current_action")

    # Reconcile checkpoint telemetry with live DB task.status after inline email send/discard.
    if task.status == "completed":
        if pending_subtasks:
            for item in pending_subtasks:
                if item not in completed_subtasks:
                    completed_subtasks.append(item)
            pending_subtasks = []
        if not completed_subtasks and current_subtask:
            completed_subtasks.append(current_subtask)
        current_subtask = None
        current_action = "Completed"
    elif task.status in ("partial", "rejected", "failed", "expired", "cancelled"):
        # A finished task must not show an active subtask or pending subtasks.
        for item in pending_subtasks:
            if item not in failed_subtasks:
                failed_subtasks.append(item)
        pending_subtasks = []
        current_subtask = None
        lowered_action = str(current_action or "").lower()
        if not lowered_action.startswith("finished") and not lowered_action.startswith("stopped"):
            current_action = f"Finished ({task.status})"
    replan_count = int(state_source.get("replan_count") or 0)
    replan_history = list(state_source.get("replan_history") or [])
    verification_reason = str(state_source.get("verification_reason") or "")
    verification_checks = dict(state_source.get("verification_checks") or {})
    if ordered_reports and verification_reason:
        # Legacy runs could claim no Excel report was requested even though a report exists.
        verification_reason = re.sub(
            r"\s*,?\s*and the task did not require an Excel report[^.]*\.",
            ".",
            verification_reason,
            flags=re.IGNORECASE,
        ).strip()
        if "excel" not in verification_reason.lower():
            verification_reason = (
                f"{verification_reason} The requested Excel report was generated and verified."
            ).strip()

    if task.status == "running":
        live_steps = list(state_source.get("executed_steps") or [])
        if live_steps:
            ordered_step_responses = [
                TaskStepResponse(
                    id=-(idx + 1),
                    task_id=task.id,
                    step_number=int(st.get("step_number") or (idx + 1)),
                    description=str(st.get("description") or ""),
                    status=str(st.get("status") or "running"),
                    result=st.get("result"),
                    created_at=task.updated_at,
                )
                for idx, st in enumerate(live_steps)
            ]
        else:
            ordered_step_responses = [
                TaskStepResponse.model_validate(step) for step in ordered_steps
            ]
        if state_source.get("operation_count") is not None:
            operations_used = int(state_source.get("operation_count") or 0)
    else:
        ordered_step_responses = [
            TaskStepResponse.model_validate(step) for step in ordered_steps
        ]
        if task.status == "completed":
            for step_resp in ordered_step_responses:
                if step_resp.status in ("approval_required", "in_progress", "pending"):
                    step_resp.status = "completed"
        elif task.status == "rejected":
            for step_resp in ordered_step_responses:
                if step_resp.status in ("approval_required", "in_progress", "pending"):
                    step_resp.status = "rejected"

    return TaskExecutionResponse(
        task_id=task.id,
        user_id=task.user_id,
        task_description=task.task_description,
        status=task.status,
        operations_used=operations_used,
        max_operations=state_source.get("max_operations") or max_operations,
        max_pages=resolved_max_pages,
        verified=resolved_verified,
        verification_reason=verification_reason,
        verification_checks=verification_checks,
        final_answer=resolved_final_answer,
        approval_reason=resolved_approval_reason,
        current_subtask=current_subtask,
        completed_subtasks=completed_subtasks,
        pending_subtasks=pending_subtasks,
        failed_subtasks=failed_subtasks,
        current_action=current_action,
        replan_count=replan_count,
        replan_history=replan_history,
        current_url=current_url,
        pages_visited=pages_visited,
        records_collected=len(extracted_records),
        extracted_records=extracted_records,
        search_results=search_results,
        generated_email_drafts=generated_email_drafts,
        recovery_events=recovery_events,
        limit_reached_reason=limit_reached_reason,
        pending_approval=(
            TaskApprovalResponse.model_validate(resolved_pending_approval)
            if resolved_pending_approval is not None
            else None
        ),
        steps=ordered_step_responses,
        reports=[ReportResponse.model_validate(report) for report in ordered_reports],
        updated_at=task.updated_at,
    )


def _persist_execution_result(
    *,
    db: Session,
    task: Task,
    current_user: User,
    result: dict,
) -> TaskApproval | None:
    """Persist execution steps, optional report, task status, and any interrupt approval."""
    final_status = result.get("final_status") or "failed"
    executed_steps = list(result.get("executed_steps") or [])
    generated_report_meta = result.get("generated_report")
    interrupt_payload = result.get("interrupt_payload")
    created_approval: TaskApproval | None = None

    try:
        db.query(TaskStep).filter(TaskStep.task_id == task.id).delete()
        for step in executed_steps:
            db.add(
                TaskStep(
                    task_id=task.id,
                    step_number=step["step_number"],
                    description=step["description"],
                    status=step["status"],
                    result=(str(step.get("result") or "")[:2000] or None),
                )
            )

        if interrupt_payload:
            now = datetime.now(timezone.utc)
            action_name = str(interrupt_payload.get("action_name") or "sensitive_action")
            action_desc = str(
                interrupt_payload.get("action_description")
                or "Sensitive action requires human approval."
            )
            action_args = sanitize_arguments_for_storage(
                interrupt_payload.get("action_arguments") or {}
            )
            db.add(
                TaskStep(
                    task_id=task.id,
                    step_number=len(executed_steps) + 1,
                    description=f"Awaiting human approval for '{action_name}'",
                    status="approval_required",
                    result=action_desc,
                )
            )
            created_approval = TaskApproval(
                task_id=task.id,
                user_id=current_user.id,
                action_name=action_name,
                action_description=action_desc,
                action_arguments=action_args,
                status="pending",
                requested_at=now,
                expires_at=now + timedelta(minutes=APPROVAL_EXPIRY_MINUTES),
            )
            db.add(created_approval)

        if generated_report_meta:
            db.add(
                Report(
                    user_id=current_user.id,
                    task_id=task.id,
                    title=generated_report_meta["title"],
                    filename=generated_report_meta["filename"],
                    relative_path=generated_report_meta["relative_path"],
                    row_count=generated_report_meta["row_count"],
                    column_count=generated_report_meta["column_count"],
                )
            )

        task.status = final_status
        db.commit()
        db.refresh(task)
        db.expire(task, ["steps", "reports", "approvals", "email_drafts"])
        if created_approval is not None:
            db.refresh(created_approval)
        logger.info(
            "Saved execution results for task_id=%s (status=%s, steps=%d).",
            task.id,
            task.status,
            len(executed_steps) + (1 if interrupt_payload else 0),
        )
        return created_approval
    except SQLAlchemyError as exc:
        db.rollback()
        if generated_report_meta:
            try:
                orphan_path = resolve_report_file_path(
                    current_user.id,
                    generated_report_meta["relative_path"],
                )
                if orphan_path.exists():
                    orphan_path.unlink()
            except Exception:
                pass
        logger.error(
            "Database error saving execution steps for task_id=%s (%s).",
            task.id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving task execution results.",
        )


@app.post("/agent/tasks/{task_id}/execute", response_model=TaskExecutionResponse)
def execute_agent_task(
    task_id: int,
    body: ExecuteTaskRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Execute a user's saved AgentX task using LangGraph, Qwen 2.5 7B, and Playwright MCP."""
    try:
        task = (
            db.query(Task)
            .options(
                joinedload(Task.steps),
                joinedload(Task.reports),
                joinedload(Task.approvals),
            )
            .filter(Task.id == task_id, Task.user_id == current_user.id)
            .first()
        )
    except SQLAlchemyError as exc:
        logger.error(
            "Database error loading task_id=%s for execution (%s).",
            task_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading task.",
        )

    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        )

    if task.id in ACTIVE_EXECUTION_TASKS:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task is already running.",
        )

    if task.status == "running":
        stale_cutoff = datetime.now(timezone.utc) - timedelta(minutes=8)
        task_updated = task.updated_at
        if task_updated is not None and task_updated.tzinfo is None:
            task_updated = task_updated.replace(tzinfo=timezone.utc)
        if task_updated is not None and task_updated > stale_cutoff:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Task is already running.",
            )
        logger.warning(
            "Task id=%s appeared stuck in 'running' since %s; allowing fresh re-run.",
            task.id,
            task.updated_at,
        )

    max_operations = body.max_operations if body else DEFAULT_MAX_OPERATIONS
    max_pages = body.max_pages if body else DEFAULT_MAX_PAGES
    logger.info(
        "Execution requested for task_id=%s by user_id=%s (max_operations=%d, max_pages=%d).",
        task.id,
        current_user.id,
        max_operations,
        max_pages,
    )

    # Reuse saved plan steps only for the first run (task was just planned).
    # After a run, task.steps holds that run's execution trace, so a fresh run
    # must plan from the task text again instead of replaying old completed steps.
    existing_plan_steps = []
    if task.status == "planned":
        existing_plan_steps = [
            {
                "step_number": step.step_number,
                "description": step.description,
            }
            for step in sorted(task.steps, key=lambda s: s.step_number)
        ]

    try:
        # Expire any stale pending approvals before starting a fresh execution run.
        now = datetime.now(timezone.utc)
        for old_approval in task.approvals:
            if old_approval.status == "pending":
                old_approval.status = "expired"
                old_approval.decided_at = now
                old_approval.decision_reason = "Superseded by a new execution run."
        if task.status != "planned":
            # Fresh run: drop old steps, reports, email drafts and checkpoint so
            # the UI does not show results or approval cards from earlier runs.
            for old_step in list(task.steps):
                db.delete(old_step)
            for old_report in list(task.reports):
                try:
                    resolve_report_file_path(
                        task.user_id, old_report.relative_path
                    ).unlink(missing_ok=True)
                except Exception:
                    pass
            db.query(Report).filter(
                Report.task_id == task.id,
                Report.user_id == current_user.id,
            ).delete(synchronize_session=False)
            db.query(EmailDraft).filter(
                EmailDraft.task_id == task.id,
                EmailDraft.user_id == current_user.id,
            ).delete(synchronize_session=False)
            postgres_checkpointer.clear_thread(get_task_thread_id(task.id))
        task.status = "running"
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database error setting task running (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while starting task execution.",
        )

    ACTIVE_EXECUTION_TASKS.add(task.id)
    try:
        user_memories = retrieve_relevant_memories(
            db, current_user.id, task.task_description, limit=5
        )

        try:
            result = run_browser_execution(
                task_description=task.task_description,
                existing_plan_steps=existing_plan_steps,
                max_operations=max_operations,
                max_pages=max_pages,
                user_id=current_user.id,
                task_id=task.id,
                user_memories=user_memories,
            )
        except Exception as exc:
            logger.error(
                "Autonomous execution failed for task_id=%s (%s: %s).",
                task.id,
                type(exc).__name__,
                exc,
            )
            try:
                task.status = "failed"
                db.commit()
            except SQLAlchemyError:
                db.rollback()
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Autonomous browser execution failed.",
            )

        created_approval = _persist_execution_result(
            db=db,
            task=task,
            current_user=current_user,
            result=result,
        )

        return _build_execution_response(
            task=task,
            operations_used=result.get("operation_count", 0),
            max_operations=max_operations,
            max_pages=max_pages,
            verified=bool(result.get("verified")),
            final_answer=result.get("final_answer", ""),
            approval_reason=result.get("approval_reason"),
            pending_approval=created_approval,
            execution_result=result,
        )
    finally:
        ACTIVE_EXECUTION_TASKS.discard(task.id)


@app.post("/agent/tasks/{task_id}/stop", response_model=TaskResponse)
def stop_agent_task(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Stop/reset a stuck or running task so the user can inspect or re-run it."""
    task = (
        db.query(Task)
        .options(joinedload(Task.steps))
        .filter(Task.id == task_id, Task.user_id == current_user.id)
        .first()
    )
    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        )
    # Signal the running workflow (if any) to stop at its next decision step.
    request_task_cancel(task.id)

    if task.status in ("running", "planning"):
        try:
            ordered = sorted(task.steps, key=lambda s: s.step_number)
            next_num = (ordered[-1].step_number + 1) if ordered else 1
            db.add(
                TaskStep(
                    task_id=task.id,
                    step_number=next_num,
                    description="Task stopped by user",
                    status="failed",
                    result="Stopped manually while running; you can re-run this task anytime.",
                )
            )
            task.status = "failed"
            db.commit()
            db.refresh(task)
            db.expire(task, ["steps"])
            logger.info("Stopped task_id=%s at user request (user_id=%s).", task.id, current_user.id)
        except SQLAlchemyError as exc:
            db.rollback()
            logger.error(
                "Database error stopping task_id=%s (%s).",
                task.id,
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Database error while stopping task.",
            )
    return _serialize_task(task)


@app.get("/agent/tasks/{task_id}/execution", response_model=TaskExecutionResponse)
def get_agent_task_execution(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the saved execution status and step results for one user-owned task."""
    try:
        task = (
            db.query(Task)
            .options(
                joinedload(Task.steps),
                joinedload(Task.reports),
                joinedload(Task.approvals),
            )
            .filter(Task.id == task_id, Task.user_id == current_user.id)
            .first()
        )
    except SQLAlchemyError as exc:
        logger.error(
            "Database error fetching execution for task_id=%s (%s).",
            task_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading task execution.",
        )

    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        )

    return _build_execution_response(task=task)


@app.post(
    "/agent/tasks/{task_id}/report/excel",
    response_model=ReportResponse,
    status_code=status.HTTP_201_CREATED,
)
def generate_task_excel_report(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a formatted Excel report for a completed user-owned task."""
    try:
        task = (
            db.query(Task)
            .options(joinedload(Task.steps))
            .filter(Task.id == task_id, Task.user_id == current_user.id)
            .first()
        )
    except SQLAlchemyError as exc:
        logger.error(
            "Database error loading task_id=%s for report (%s).",
            task_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading task.",
        )

    if task is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Task not found.",
        )

    if task.status != "completed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Task must complete browser execution before generating an Excel report.",
        )

    browser_observations = [
        {
            "tool_name": (
                "browser_navigate"
                if step.description.startswith("Navigate to ")
                else "browser_snapshot"
            ),
            "arguments": {},
            "success": step.status == "completed",
            "content": step.result or "",
        }
        for step in sorted(task.steps, key=lambda s: s.step_number)
        if step.status == "completed"
        and step.result
        and (
            step.description.startswith("Navigate to ")
            or step.description.startswith("Run browser_")
        )
    ]

    if not browser_observations:
        raise HTTPException(
            status_code=422,
            detail="No sufficient browser observation data is available to generate an Excel report.",
        )

    try:
        excel_input, skip_reason = extract_structured_report_data(
            task.task_description,
            browser_observations,
        )
    except Exception as exc:
        logger.error(
            "Excel structured extraction failed for task_id=%s (%s).",
            task.id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to extract structured report data with local Ollama model.",
        )

    if excel_input is None:
        raise HTTPException(
            status_code=422,
            detail=skip_reason or "Insufficient structured data to create an Excel report.",
        )

    try:
        report_meta = generate_excel_report(
            user_id=current_user.id,
            task_id=task.id,
            report_input=excel_input,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=str(exc),
        )
    except Exception as exc:
        logger.error("Failed to create Excel file (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate Excel workbook.",
        )

    try:
        db_report = Report(
            user_id=current_user.id,
            task_id=task.id,
            title=report_meta["title"],
            filename=report_meta["filename"],
            relative_path=report_meta["relative_path"],
            row_count=report_meta["row_count"],
            column_count=report_meta["column_count"],
        )
        db.add(db_report)
        db.commit()
        db.refresh(db_report)
        return ReportResponse.model_validate(db_report)
    except SQLAlchemyError as exc:
        db.rollback()
        try:
            orphan_path = resolve_report_file_path(
                current_user.id,
                report_meta["relative_path"],
            )
            if orphan_path.exists():
                orphan_path.unlink()
        except Exception:
            pass
        logger.error("Database error saving report metadata (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving report metadata.",
        )


@app.get("/agent/reports", response_model=list[ReportListItemResponse])
def list_user_reports(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return all Excel reports owned by the authenticated user."""
    try:
        reports = (
            db.query(Report)
            .options(joinedload(Report.task))
            .filter(Report.user_id == current_user.id)
            .order_by(Report.created_at.desc(), Report.id.desc())
            .all()
        )
        return [
            ReportListItemResponse(
                id=report.id,
                user_id=report.user_id,
                task_id=report.task_id,
                title=report.title,
                filename=report.filename,
                row_count=report.row_count,
                column_count=report.column_count,
                created_at=report.created_at,
                task_description=report.task.task_description if report.task else "",
            )
            for report in reports
        ]
    except SQLAlchemyError as exc:
        logger.error("Database error listing user reports (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading reports.",
        )


@app.get("/agent/system-status", response_model=SystemStatusResponse)
def get_system_status(current_user: User = Depends(get_current_user)):
    """Return safe, non-secret auth method and local AI model status."""
    has_google = bool(current_user.google_id)
    has_password = bool(current_user.password_hash)
    if has_google and has_password:
        auth_method = "Google Sign-In & Email/Password"
    elif has_google:
        auth_method = "Google Sign-In"
    else:
        auth_method = "Email & Password"

    ai_model = OLLAMA_MODEL or "Not configured"
    ollama_status = "unreachable"
    ollama_model_ready = False

    if OLLAMA_BASE_URL:
        try:
            resp = http_requests.get(
                f"{OLLAMA_BASE_URL.rstrip('/')}/api/tags",
                timeout=2,
            )
            if resp.ok:
                models = [
                    m.get("name", "") for m in resp.json().get("models", [])
                ]
                ollama_model_ready = any(
                    m == ai_model or m.startswith(f"{ai_model}:")
                    for m in models
                )
                ollama_status = "connected" if ollama_model_ready else "model_missing"
        except Exception:
            ollama_status = "unreachable"

    return SystemStatusResponse(
        auth_method=auth_method,
        ai_model=ai_model,
        ollama_status=ollama_status,
        ollama_model_ready=ollama_model_ready,
    )


@app.get("/agent/tasks/{task_id}/reports", response_model=list[ReportResponse])
def list_task_reports(
    task_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return all Excel reports generated for an authenticated user's task."""
    try:
        task = (
            db.query(Task)
            .filter(Task.id == task_id, Task.user_id == current_user.id)
            .first()
        )
        if task is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Task not found.",
            )

        reports = (
            db.query(Report)
            .filter(Report.task_id == task.id, Report.user_id == current_user.id)
            .order_by(Report.created_at.desc(), Report.id.desc())
            .all()
        )
        return [ReportResponse.model_validate(report) for report in reports]
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        logger.error("Database error listing task reports (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading task reports.",
        )


@app.get("/agent/reports/{report_id}/download")
def download_report(
    report_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Download a private Excel (.xlsx) report belonging to the authenticated user."""
    try:
        report = (
            db.query(Report)
            .filter(Report.id == report_id, Report.user_id == current_user.id)
            .first()
        )
    except SQLAlchemyError as exc:
        logger.error("Database error fetching report_id=%s (%s).", report_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading report.",
        )

    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report not found.",
        )

    try:
        file_path = resolve_report_file_path(current_user.id, report.relative_path)
    except ValueError as exc:
        logger.warning("Blocked unsafe report download path for report_id=%s: %s", report_id, exc)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid report file path.",
        )

    if not file_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report file not found on server.",
        )

    return FileResponse(
        path=str(file_path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=report.filename,
    )


@app.delete("/agent/reports/{report_id}")
def delete_agent_report(
    report_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a user-owned Excel report row and its stored .xlsx file."""
    try:
        report = (
            db.query(Report)
            .filter(Report.id == report_id, Report.user_id == current_user.id)
            .first()
        )
    except SQLAlchemyError as exc:
        logger.error(
            "Database error fetching report_id=%s for delete (%s).",
            report_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading report.",
        )

    if report is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Report not found.",
        )

    file_path = None
    try:
        file_path = resolve_report_file_path(current_user.id, report.relative_path)
    except ValueError:
        file_path = None

    try:
        db.delete(report)
        db.commit()
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error(
            "Database error deleting report_id=%s (%s).",
            report_id,
            type(exc).__name__,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while deleting report.",
        )

    if file_path is not None:
        try:
            if file_path.is_file():
                file_path.unlink()
        except OSError:
            pass

    logger.info("Deleted report_id=%s for user_id=%s.", report_id, current_user.id)
    return {"deleted": True, "report_id": report_id}


@app.get("/agent/approvals", response_model=list[TaskApprovalResponse])
def list_pending_approvals(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List pending Human-in-the-Loop approval requests for the authenticated user."""
    try:
        pending_rows = (
            db.query(TaskApproval)
            .filter(
                TaskApproval.user_id == current_user.id,
                TaskApproval.status == "pending",
            )
            .order_by(TaskApproval.requested_at.desc(), TaskApproval.id.desc())
            .all()
        )
        now = datetime.now(timezone.utc)
        any_expired = False
        active_pending: list[TaskApproval] = []
        for approval in pending_rows:
            task = (
                db.query(Task)
                .filter(Task.id == approval.task_id, Task.user_id == current_user.id)
                .first()
            )
            if _expire_approval_if_needed(approval, task=task, now=now):
                any_expired = True
            else:
                active_pending.append(approval)

        if any_expired:
            db.commit()

        return [
            TaskApprovalResponse.model_validate(item) for item in active_pending
        ]
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database error listing approvals (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading pending approvals.",
        )


@app.get("/agent/approvals/{approval_id}", response_model=TaskApprovalResponse)
def get_approval_detail(
    approval_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return one approval request owned by the authenticated user."""
    try:
        approval = (
            db.query(TaskApproval)
            .filter(
                TaskApproval.id == approval_id,
                TaskApproval.user_id == current_user.id,
            )
            .first()
        )
        if approval is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Approval request not found.",
            )

        task = (
            db.query(Task)
            .filter(Task.id == approval.task_id, Task.user_id == current_user.id)
            .first()
        )
        if _expire_approval_if_needed(approval, task=task):
            db.commit()
            db.refresh(approval)

        return TaskApprovalResponse.model_validate(approval)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database error fetching approval_id=%s (%s).", approval_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while loading approval details.",
        )


@app.post("/agent/approvals/{approval_id}/approve", response_model=ApprovalActionResponse)
def approve_agent_action(
    approval_id: int,
    body: ApprovalDecisionRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Approve a pending action in PostgreSQL and resume the paused LangGraph workflow."""
    now = datetime.now(timezone.utc)
    try:
        approval = (
            db.query(TaskApproval)
            .filter(
                TaskApproval.id == approval_id,
                TaskApproval.user_id == current_user.id,
            )
            .with_for_update()
            .first()
        )
        if approval is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Approval request not found.",
            )

        task = (
            db.query(Task)
            .filter(Task.id == approval.task_id, Task.user_id == current_user.id)
            .with_for_update()
            .first()
        )
        if task is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Associated task not found.",
            )

        if _expire_approval_if_needed(approval, task=task, now=now):
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="Approval request has expired.",
            )

        if approval.status == "expired":
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="Approval request has expired.",
            )

        if approval.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Approval request has already been {approval.status}.",
            )

        if task.status != "approval_required":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Task cannot resume from status '{task.status}'.",
            )

        # Retrieve original DB-stored action details (never trust frontend action args).
        stored_action_name = approval.action_name
        stored_action_args = dict(approval.action_arguments or {})
        decision_reason = (
            body.reason.strip()
            if body and body.reason and body.reason.strip()
            else "Approved by user."
        )

        # Lock decision in DB before resuming to prevent concurrent replay.
        approval.status = "approved"
        approval.decided_at = now
        approval.decision_reason = decision_reason
        task.status = "running"
        db.commit()
        db.refresh(approval)
        db.refresh(task)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database transaction error approving approval_id=%s (%s).", approval_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while recording approval.",
        )

    logger.info(
        "Approval id=%s granted by user_id=%s for task_id=%s (action=%s).",
        approval.id,
        current_user.id,
        task.id,
        stored_action_name,
    )

    try:
        result = resume_browser_execution(
            task_id=task.id,
            approved=True,
            action_name=stored_action_name,
            action_arguments=stored_action_args,
            decision_reason=decision_reason,
        )
    except Exception as exc:
        logger.error(
            "Failed to resume task_id=%s after approval (%s: %s).",
            task.id,
            type(exc).__name__,
            exc,
        )
        try:
            task.status = "failed"
            db.commit()
        except SQLAlchemyError:
            db.rollback()
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to resume paused workflow after approval.",
        )

    follow_up_approval = _persist_execution_result(
        db=db,
        task=task,
        current_user=current_user,
        result=result,
    )

    execution_response = _build_execution_response(
        task=task,
        operations_used=result.get("operation_count", 0),
        verified=bool(result.get("verified")),
        final_answer=result.get("final_answer", ""),
        approval_reason=result.get("approval_reason"),
        pending_approval=follow_up_approval,
        execution_result=result,
    )
    return ApprovalActionResponse(
        approval=TaskApprovalResponse.model_validate(approval),
        execution=execution_response,
    )


@app.post("/agent/approvals/{approval_id}/reject", response_model=ApprovalActionResponse)
def reject_agent_action(
    approval_id: int,
    body: ApprovalDecisionRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Reject a pending action in PostgreSQL and terminate the paused action safely."""
    now = datetime.now(timezone.utc)
    try:
        approval = (
            db.query(TaskApproval)
            .filter(
                TaskApproval.id == approval_id,
                TaskApproval.user_id == current_user.id,
            )
            .with_for_update()
            .first()
        )
        if approval is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Approval request not found.",
            )

        task = (
            db.query(Task)
            .filter(Task.id == approval.task_id, Task.user_id == current_user.id)
            .with_for_update()
            .first()
        )
        if task is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Associated task not found.",
            )

        if _expire_approval_if_needed(approval, task=task, now=now):
            db.commit()
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="Approval request has expired.",
            )

        if approval.status == "expired":
            raise HTTPException(
                status_code=status.HTTP_410_GONE,
                detail="Approval request has expired.",
            )

        if approval.status != "pending":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Approval request has already been {approval.status}.",
            )

        decision_reason = (
            body.reason.strip()
            if body and body.reason and body.reason.strip()
            else "Rejected by user."
        )
        approval.status = "rejected"
        approval.decided_at = now
        approval.decision_reason = decision_reason
        db.commit()
        db.refresh(approval)
        db.refresh(task)
    except HTTPException:
        raise
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database transaction error rejecting approval_id=%s (%s).", approval_id, type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while recording rejection.",
        )

    logger.info(
        "Approval id=%s rejected by user_id=%s for task_id=%s (action=%s).",
        approval.id,
        current_user.id,
        task.id,
        approval.action_name,
    )

    try:
        result = resume_browser_execution(
            task_id=task.id,
            approved=False,
            action_name=approval.action_name,
            action_arguments=dict(approval.action_arguments or {}),
            decision_reason=decision_reason,
        )
    except Exception as exc:
        logger.error(
            "Failed to finalize rejected task_id=%s (%s: %s).",
            task.id,
            type(exc).__name__,
            exc,
        )
        result = {
            "final_status": "rejected",
            "verified": False,
            "final_answer": f"Action '{approval.action_name}' was rejected ({decision_reason}).",
            "executed_steps": [
                {
                    "step_number": len(task.steps) + 1,
                    "description": f"Human approval for '{approval.action_name}'",
                    "status": "rejected",
                    "result": decision_reason,
                }
            ],
            "operation_count": 0,
        }

    _persist_execution_result(
        db=db,
        task=task,
        current_user=current_user,
        result=result,
    )

    execution_response = _build_execution_response(
        task=task,
        operations_used=result.get("operation_count", 0),
        verified=False,
        final_answer=result.get("final_answer", ""),
        approval_reason=decision_reason,
        pending_approval=None,
    )
    return ApprovalActionResponse(
        approval=TaskApprovalResponse.model_validate(approval),
        execution=execution_response,
    )


# ---------------------------------------------------------------------------
# Phase 9: Persistent Conversation History & Agent Memory Endpoints
# ---------------------------------------------------------------------------


def _serialize_conversation_summary(conv) -> ConversationSummaryResponse:
    """Build a summary view for a Conversation without exposing internals."""
    ordered = get_ordered_messages(conv)
    preview = ""
    if ordered:
        preview = ordered[-1].content[:120]
    return ConversationSummaryResponse(
        id=conv.id,
        user_id=conv.user_id,
        thread_id=conv.thread_id,
        message_count=len(ordered),
        preview=preview,
        created_at=conv.created_at,
    )


@app.post(
    "/agent/conversations",
    response_model=ConversationSummaryResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_agent_conversation(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new persistent chat conversation for the authenticated user."""
    try:
        conv = create_conversation(db, current_user.id)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed creating conversation (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create conversation.",
        )
    return _serialize_conversation_summary(conv)


@app.get(
    "/agent/conversations",
    response_model=list[ConversationSummaryResponse],
)
def list_agent_conversations(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return all persistent chat conversations belonging to the current user."""
    convs = list_conversations(db, current_user.id)
    return [_serialize_conversation_summary(c) for c in convs]


@app.get(
    "/agent/conversations/{conversation_id}",
    response_model=ConversationDetailResponse,
)
def get_agent_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return one conversation and its chronologically ordered messages."""
    conv = get_conversation(db, current_user.id, conversation_id)
    if not conv:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )
    ordered = get_ordered_messages(conv)
    return ConversationDetailResponse(
        id=conv.id,
        user_id=conv.user_id,
        thread_id=conv.thread_id,
        created_at=conv.created_at,
        messages=[ChatMessageResponse.model_validate(m) for m in ordered],
    )


@app.delete("/agent/conversations/{conversation_id}")
def delete_agent_conversation(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a conversation thread owned by the authenticated user."""
    try:
        deleted = delete_conversation(db, current_user.id, conversation_id)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed deleting conversation (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while deleting conversation.",
        )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )
    return {"deleted": True, "conversation_id": conversation_id}


@app.post(
    "/agent/conversations/{conversation_id}/messages",
    response_model=SendMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
def post_agent_conversation_message(
    conversation_id: int,
    body: SendMessageRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save a user message, generate an assistant reply with memory context, and extract new memories."""
    try:
        result = send_message_and_generate_reply(
            db,
            user_id=current_user.id,
            conversation_id=conversation_id,
            content=body.content,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed saving conversation message (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving message.",
        )

    if result is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Conversation not found.",
        )

    return SendMessageResponse(
        conversation_id=result["conversation_id"],
        thread_id=result["thread_id"],
        user_message=ChatMessageResponse.model_validate(result["user_message"]),
        assistant_message=ChatMessageResponse.model_validate(result["assistant_message"]),
        memories_used=result.get("memories_used", []),
        extracted_memories=[
            MemoryResponse.model_validate(m) for m in result["extracted_memories"]
        ],
    )


@app.get(
    "/agent/memories",
    response_model=list[MemoryResponse],
)
def list_agent_memories(
    category: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List saved user memories belonging strictly to the authenticated user."""
    try:
        memories = list_memories(db, current_user.id, category=category)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    return [MemoryResponse.model_validate(m) for m in memories]


@app.post(
    "/agent/memories",
    response_model=MemoryResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_agent_memory(
    body: MemoryCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Save a new user memory/preference after safety & deduplication checks."""
    try:
        mem, _created = save_memory(
            db, current_user.id, body.memory, category=body.category
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed saving memory (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving memory.",
        )
    return MemoryResponse.model_validate(mem)


@app.patch(
    "/agent/memories/{memory_id}",
    response_model=MemoryResponse,
)
def patch_agent_memory(
    memory_id: int,
    body: MemoryUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Update a memory owned by the authenticated user."""
    if body.memory is None and body.category is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provide memory text or category to update.",
        )
    try:
        mem = update_memory(
            db,
            current_user.id,
            memory_id,
            memory_text=body.memory,
            category=body.category,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed updating memory (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while updating memory.",
        )

    if not mem:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found.",
        )
    return MemoryResponse.model_validate(mem)


@app.delete("/agent/memories/{memory_id}")
def delete_agent_memory(
    memory_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete a memory owned by the authenticated user."""
    try:
        deleted = delete_memory(db, current_user.id, memory_id)
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed deleting memory (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while deleting memory.",
        )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Memory not found.",
        )
    return {"deleted": True, "memory_id": memory_id}


# ---------------------------------------------------------------------------
# Phase 11: Dynamic Web Search, Document Intelligence & Gmail Integration
# ---------------------------------------------------------------------------


@app.get("/agent/search")
def search_agent_web(
    q: str = Query(min_length=1, max_length=400),
    max_results: int = Query(default=6, ge=1, le=20),
    current_user: User = Depends(get_current_user),
):
    """Run dynamic DuckDuckGo web search and return verified, deduplicated results."""
    _ = current_user
    return search_web_results(q, max_results=max_results)


def _serialize_document_summary(doc) -> DocumentSummaryResponse:
    return DocumentSummaryResponse(
        id=doc.id,
        user_id=doc.user_id,
        original_filename=doc.original_filename,
        file_type=doc.file_type,
        file_size_bytes=doc.file_size_bytes,
        summary=doc.summary,
        extracted_text_preview=(doc.extracted_text or "")[:300],
        table_count=len(doc.structured_tables or []),
        created_at=doc.created_at,
    )


@app.post(
    "/agent/documents/upload",
    response_model=DocumentSummaryResponse,
    status_code=status.HTTP_201_CREATED,
)
async def upload_agent_document(
    file: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Upload PDF/TXT/DOCX/CSV/XLSX safely into the user's private workspace."""
    raw_bytes = await file.read(MAX_UPLOAD_SIZE_BYTES + 1)
    if len(raw_bytes) > MAX_UPLOAD_SIZE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Uploaded file exceeds the 10 MB size limit.",
        )

    try:
        doc = upload_and_process_document(
            db,
            user_id=current_user.id,
            original_filename=file.filename or "document",
            raw_bytes=raw_bytes,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Database error saving document (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while saving uploaded document.",
        )
    return _serialize_document_summary(doc)


@app.get("/agent/documents", response_model=list[DocumentSummaryResponse])
def list_agent_documents(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List uploaded documents belonging strictly to the authenticated user."""
    docs = list_user_documents(db, current_user.id)
    return [_serialize_document_summary(d) for d in docs]


@app.get("/agent/documents/{doc_id}", response_model=DocumentDetailResponse)
def get_agent_document(
    doc_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return full extracted text and tables for a user-owned document."""
    doc = get_user_document(db, current_user.id, doc_id)
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )
    return DocumentDetailResponse(
        id=doc.id,
        user_id=doc.user_id,
        original_filename=doc.original_filename,
        file_type=doc.file_type,
        file_size_bytes=doc.file_size_bytes,
        summary=doc.summary,
        extracted_text=doc.extracted_text,
        structured_tables=list(doc.structured_tables or []),
        created_at=doc.created_at,
    )


@app.post("/agent/documents/{doc_id}/analyze", response_model=DocumentAnalyzeResponse)
def analyze_agent_document(
    doc_id: int,
    body: DocumentAnalyzeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Answer a question or summarize using ONLY the user's uploaded document."""
    doc = get_user_document(db, current_user.id, doc_id)
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )
    try:
        answer = answer_document_question(doc, body.question)
    except Exception as exc:
        logger.error("Document analysis error (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not analyze document with local AI model.",
        )
    return DocumentAnalyzeResponse(
        document_id=doc.id,
        original_filename=doc.original_filename,
        question=body.question,
        answer=answer,
    )


@app.post("/agent/documents/{doc_id}/report/excel", response_model=ReportResponse)
def export_agent_document_excel(
    doc_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Generate a downloadable formatted Excel report from a user-owned document."""
    doc = get_user_document(db, current_user.id, doc_id)
    if doc is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )
    try:
        export_task = Task(
            user_id=current_user.id,
            task_description=f"Document Excel export: {doc.original_filename}",
            status="completed",
        )
        db.add(export_task)
        db.commit()
        db.refresh(export_task)

        meta = export_document_to_excel(
            db,
            doc=doc,
            user_id=current_user.id,
            task_id=export_task.id,
        )
        rep = db.query(Report).filter(Report.id == meta["report_id"]).first()
        return ReportResponse.model_validate(rep)
    except ValueError as exc:
        db.rollback()
        _delete_failed_export_task(db, current_user.id, export_task.id)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except Exception as exc:
        db.rollback()
        _delete_failed_export_task(db, current_user.id, export_task.id)
        logger.error("Document Excel export failed (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed generating Excel report from document.",
        )


def _delete_failed_export_task(db: Session, user_id: int, task_id: int) -> None:
    """Remove the placeholder task row created by a failed document export."""
    try:
        row = (
            db.query(Task)
            .filter(Task.id == task_id, Task.user_id == user_id)
            .first()
        )
        if row is not None:
            db.delete(row)
            db.commit()
    except SQLAlchemyError:
        db.rollback()


@app.delete("/agent/documents/{doc_id}")
def remove_agent_document(
    doc_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Delete an uploaded document owned by the authenticated user."""
    deleted = delete_user_document(db, current_user.id, doc_id)
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Document not found.",
        )
    return {"deleted": True, "document_id": doc_id}


@app.get("/agent/gmail/status", response_model=GmailStatusResponse)
def get_agent_gmail_status(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return safe Gmail OAuth connection status for the authenticated user."""
    return GmailStatusResponse(**get_gmail_status(db, current_user))


@app.post("/agent/gmail/connect", response_model=GmailConnectResponse)
def connect_agent_gmail(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Initiate Gmail OAuth 2.0 flow with single-use anti-CSRF state."""
    try:
        auth_url = build_gmail_auth_url(db, current_user)
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        )
    return GmailConnectResponse(auth_url=auth_url)


@app.get("/agent/gmail/callback")
def agent_gmail_oauth_callback(
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
):
    """Validate OAuth callback state, enforce Google account match, and store encrypted tokens."""
    cfg = _get_gmail_oauth_settings()
    frontend_base = cfg["frontend_redirect"].rstrip("/")

    if error:
        return RedirectResponse(
            url=f"{frontend_base}/?gmail=error&reason={quote(error)}"
        )
    if not code or not state:
        return RedirectResponse(
            url=f"{frontend_base}/?gmail=error&reason={quote('Missing authorization code or state.')}"
        )

    try:
        complete_gmail_oauth_callback(db, code=code, state_token=state)
        return RedirectResponse(url=f"{frontend_base}/?gmail=connected")
    except PermissionError as exc:
        logger.warning("Gmail OAuth verification blocked: %s", exc)
        return RedirectResponse(
            url=f"{frontend_base}/?gmail=error&reason={quote(str(exc))}"
        )
    except Exception as exc:
        safe_code = getattr(exc, "error", None) or type(exc).__name__
        logger.error("Gmail OAuth callback error (%s).", safe_code)
        return RedirectResponse(
            url=f"{frontend_base}/?gmail=error&reason={quote(f'Gmail OAuth authorization failed ({safe_code}).')}"
        )


@app.post("/agent/gmail/disconnect")
def disconnect_agent_gmail(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Disconnect and revoke stored Gmail credentials for the current user."""
    disconnected = disconnect_gmail(db, current_user.id)
    return {"disconnected": disconnected}


@app.get("/agent/emails", response_model=list[EmailDraftResponse])
def list_agent_emails(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """List user-owned email drafts, pending confirmations, sent, and failed history."""
    drafts = list_user_email_drafts(db, current_user.id)
    return [EmailDraftResponse(**serialize_email_draft(d, db)) for d in drafts]


@app.post(
    "/agent/emails/drafts",
    response_model=EmailDraftResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_agent_email_draft(
    body: EmailDraftCreateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Create a new editable email draft (starts unapproved)."""
    if body.task_id is not None:
        task = (
            db.query(Task)
            .filter(Task.id == body.task_id, Task.user_id == current_user.id)
            .first()
        )
        if task is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Associated task not found.",
            )
    try:
        draft = create_email_draft(
            db,
            user_id=current_user.id,
            task_id=body.task_id,
            company_name=body.company_name,
            recipient_email=body.recipient_email,
            cc_emails=body.cc_emails,
            bcc_emails=body.bcc_emails,
            subject=body.subject,
            body=body.body,
            selection_reason=body.selection_reason,
            source_url=body.source_url,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed creating email draft (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while creating email draft.",
        )
    return EmailDraftResponse(**serialize_email_draft(draft, db))


@app.patch("/agent/emails/{draft_id}", response_model=EmailDraftResponse)
def patch_agent_email_draft(
    draft_id: int,
    body: EmailDraftUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Edit an unsent email draft. Any change automatically invalidates prior approval."""
    try:
        draft = update_email_draft(
            db,
            user_id=current_user.id,
            draft_id=draft_id,
            updates=body.model_dump(exclude_unset=True),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Email draft not found.",
        )
    return EmailDraftResponse(**serialize_email_draft(draft, db))


@app.delete("/agent/emails/{draft_id}")
def delete_agent_email_draft(
    draft_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Permanently delete a user-owned email draft or sent history entry."""
    try:
        deleted = delete_email_draft(
            db,
            user_id=current_user.id,
            draft_id=draft_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except SQLAlchemyError as exc:
        db.rollback()
        logger.error("Failed deleting email draft (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Database error while deleting email.",
        )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Email draft not found.",
        )
    return {"deleted": True, "draft_id": draft_id}


@app.post("/agent/emails/{draft_id}/approve", response_model=EmailDraftResponse)
def approve_agent_email_draft(
    draft_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Explicitly confirm and lock approval hash for recipient/CC/BCC/subject/body."""
    try:
        draft = approve_email_draft(
            db,
            user_id=current_user.id,
            draft_id=draft_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Email draft not found.",
        )
    return EmailDraftResponse(**serialize_email_draft(draft, db))


@app.post("/agent/emails/{draft_id}/discard", response_model=EmailDraftResponse)
def discard_agent_email_draft(
    draft_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Discard an unsent email draft."""
    try:
        draft = discard_email_draft(
            db,
            user_id=current_user.id,
            draft_id=draft_id,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Email draft not found.",
        )
    return EmailDraftResponse(**serialize_email_draft(draft, db))


@app.post("/agent/emails/{draft_id}/send", response_model=EmailDraftResponse)
def send_agent_email_draft(
    draft_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Send an explicitly approved email using the authenticated user's connected Gmail."""
    try:
        draft = send_approved_email(
            db,
            user=current_user,
            draft_id=draft_id,
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        )
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Email draft not found.",
        )
    return EmailDraftResponse(**serialize_email_draft(draft, db))


@app.post("/agent/emails/{draft_id}/approve-and-send", response_model=EmailDraftResponse)
def approve_and_send_agent_email_draft(
    draft_id: int,
    body: EmailDraftUpdateRequest | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """One-step human approval + immediate Gmail send (attaches task Excel report if present)."""
    try:
        draft = approve_and_send_email_draft(
            db,
            user=current_user,
            draft_id=draft_id,
            updates=body.model_dump(exclude_unset=True) if body is not None else None,
        )
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        )
    except PermissionError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        )
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Email draft not found.",
        )
    return EmailDraftResponse(**serialize_email_draft(draft, db))


