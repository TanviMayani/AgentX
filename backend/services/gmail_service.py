"""
Secure Gmail OAuth 2.0 & Real Email Sending service for AgentX (Phase 11).

Security guarantees:
- Tokens encrypted at rest with Fernet (`GMAIL_ENCRYPTION_KEY`).
- Single-use anti-CSRF / PKCE state tokens stored in `gmail_oauth_states`.
- Verifies that the connected Google email matches the authenticated AgentX user.
- Never exposes access tokens, refresh tokens, client secrets, or raw OAuth headers
  to React or Qwen.
- Qwen never calls Gmail send directly; every send requires explicit user confirmation
  bound by SHA-256 `approval_hash` to the exact recipient/CC/BCC/subject/body.
- Any edit after approval invalidates approval immediately.
- Row-level locking (`with_for_update`) prevents duplicate/replayed sends.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
import hashlib
import json
import logging
import os
import re
import secrets
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from dotenv import load_dotenv
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from pydantic import BaseModel, Field
import requests as http_requests
from sqlalchemy.orm import Session

from agent_models import EmailDraft, GmailConnection, GmailOAuthState, Report, Task, TaskApproval, TaskStep
from database import User
from agents.planner import ensure_ollama_config
from services.excel_service import resolve_report_file_path
from services.research_helper import record_missing_lines
from services.search_service import extract_verified_emails_from_text

load_dotenv()

# Google OAuth frequently reorders or expands previously granted OpenID/user scopes.
os.environ.setdefault("OAUTHLIB_RELAX_TOKEN_SCOPE", "1")

logger = logging.getLogger("google-login-api.gmail")

GMAIL_SCOPES: list[str] = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/gmail.send",
]
OAUTH_STATE_TTL_MINUTES = 10
EMAIL_ADDRESS_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]{2,}$")


class GeneratedEmailItemSchema(BaseModel):
    """Single personalized draft structure returned by Qwen."""

    company_name: str = Field(default="")
    recipient_email: str = Field(default="")
    cc_emails: str = Field(default="")
    bcc_emails: str = Field(default="")
    subject: str = Field(min_length=1)
    body: str = Field(min_length=1)
    selection_reason: str = Field(default="")
    source_url: str = Field(default="")


class GeneratedEmailsListSchema(BaseModel):
    """Wrapper schema for LLM email draft generation."""

    drafts: list[GeneratedEmailItemSchema] = Field(default_factory=list)


def _strip_code_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _get_gmail_oauth_settings() -> dict[str, str]:
    """Load Gmail OAuth settings from backend/.env without hardcoding secrets."""
    client_id = os.getenv("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.getenv("GOOGLE_CLIENT_SECRET", "").strip()
    redirect_uri = os.getenv(
        "GMAIL_REDIRECT_URI",
        "http://localhost:8000/agent/gmail/callback",
    ).strip()
    frontend_redirect = os.getenv(
        "GMAIL_FRONTEND_REDIRECT_URL",
        "http://localhost:5173",
    ).strip()
    return {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
        "frontend_redirect": frontend_redirect,
    }


def is_gmail_oauth_configured() -> bool:
    """Return True when required Google OAuth & encryption settings are configured."""
    cfg = _get_gmail_oauth_settings()
    enc_key = os.getenv("GMAIL_ENCRYPTION_KEY", "").strip()
    return bool(cfg["client_id"] and cfg["client_secret"] and cfg["redirect_uri"] and enc_key)


def _get_fernet() -> Fernet:
    """Return Fernet cipher configured via `GMAIL_ENCRYPTION_KEY`."""
    raw_key = os.getenv("GMAIL_ENCRYPTION_KEY", "").strip()
    if not raw_key:
        raise RuntimeError(
            "GMAIL_ENCRYPTION_KEY is not configured in backend/.env."
        )
    try:
        return Fernet(raw_key.encode("utf-8"))
    except Exception as exc:
        raise RuntimeError("Invalid GMAIL_ENCRYPTION_KEY format.") from exc


def encrypt_secret(plain_text: str) -> str:
    """Encrypt an OAuth token at rest using Fernet symmetric encryption."""
    if not plain_text:
        return ""
    return _get_fernet().encrypt(plain_text.encode("utf-8")).decode("utf-8")


def decrypt_secret(cipher_text: str | None) -> str:
    """Decrypt an encrypted OAuth token strictly inside the backend."""
    if not cipher_text:
        return ""
    try:
        return _get_fernet().decrypt(cipher_text.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise PermissionError(
            "Stored Gmail credentials could not be decrypted. Please reconnect Gmail."
        ) from exc


def _build_client_config(cfg: dict[str, str]) -> dict[str, Any]:
    if not cfg["client_id"] or not cfg["client_secret"]:
        raise RuntimeError(
            "GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET must be set in backend/.env."
        )
    return {
        "web": {
            "client_id": cfg["client_id"],
            "client_secret": cfg["client_secret"],
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [cfg["redirect_uri"]],
        }
    }


def build_gmail_auth_url(db: Session, user: User) -> str:
    """
    Create a single-use CSRF/PKCE state token in PostgreSQL and return
    the Google OAuth consent URL requesting minimal Gmail permissions.
    """
    cfg = _get_gmail_oauth_settings()
    _get_fernet()  # Ensure encryption key is valid before starting OAuth.

    state_token = secrets.token_urlsafe(32)
    code_verifier = secrets.token_urlsafe(64)
    now = datetime.now(timezone.utc)

    state_row = GmailOAuthState(
        user_id=user.id,
        state_token=state_token,
        code_verifier=code_verifier,
        used=False,
        expires_at=now + timedelta(minutes=OAUTH_STATE_TTL_MINUTES),
    )
    db.add(state_row)
    db.commit()

    flow = Flow.from_client_config(
        _build_client_config(cfg),
        scopes=GMAIL_SCOPES,
        redirect_uri=cfg["redirect_uri"],
        code_verifier=code_verifier,
    )
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        state=state_token,
        login_hint=user.email,
    )
    logger.info("Generated Gmail OAuth URL for user_id=%s.", user.id)
    return auth_url


def _fetch_google_userinfo_email(access_token: str) -> str:
    """Verify which Google email granted the OAuth access token."""
    resp = http_requests.get(
        "https://openidconnect.googleapis.com/v1/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=15,
    )
    if resp.status_code != 200:
        raise PermissionError("Could not verify connected Google account identity.")
    data = resp.json()
    email = str(data.get("email") or "").strip()
    verified = bool(data.get("email_verified", False))
    if not email or not verified:
        raise PermissionError("Connected Google email is missing or unverified.")
    return email


def complete_gmail_oauth_callback(
    db: Session,
    *,
    code: str,
    state_token: str,
    userinfo_fetcher=_fetch_google_userinfo_email,
) -> tuple[User, GmailConnection]:
    """
    Validate anti-CSRF state, exchange authorization code, verify the Google
    account matches the authenticated AgentX user, and store encrypted tokens.
    """
    now = datetime.now(timezone.utc)
    state_row = (
        db.query(GmailOAuthState)
        .filter(GmailOAuthState.state_token == state_token)
        .with_for_update()
        .first()
    )
    if state_row is None:
        raise PermissionError("Invalid Gmail OAuth state parameter.")
    if state_row.used:
        raise PermissionError("Gmail OAuth state has already been used.")
    expires_at = (
        state_row.expires_at
        if state_row.expires_at.tzinfo is not None
        else state_row.expires_at.replace(tzinfo=timezone.utc)
    )
    if expires_at <= now:
        state_row.used = True
        db.commit()
        raise PermissionError("Gmail OAuth session expired. Please try connecting again.")

    user = db.query(User).filter(User.id == state_row.user_id).first()
    if user is None:
        state_row.used = True
        db.commit()
        raise PermissionError("Associated AgentX user account not found.")

    state_row.used = True
    db.commit()

    cfg = _get_gmail_oauth_settings()
    os.environ["OAUTHLIB_RELAX_TOKEN_SCOPE"] = "1"
    flow = Flow.from_client_config(
        _build_client_config(cfg),
        scopes=GMAIL_SCOPES,
        redirect_uri=cfg["redirect_uri"],
        code_verifier=state_row.code_verifier,
    )
    flow.fetch_token(code=code)
    creds = flow.credentials
    if not creds or not creds.token:
        raise PermissionError("Google did not return an OAuth access token.")

    gmail_email = userinfo_fetcher(creds.token)
    if gmail_email.lower() != user.email.lower():
        raise PermissionError(
            f"Connected Google account '{gmail_email}' does not match your AgentX account "
            f"('{user.email}'). Please authorize using your AgentX Google email."
        )

    granted_scopes = list(creds.scopes or GMAIL_SCOPES)
    if "https://www.googleapis.com/auth/gmail.send" not in granted_scopes:
        raise PermissionError(
            "Gmail send permission ('gmail.send') was not granted. Please approve send permission."
        )

    expiry = creds.expiry
    if expiry is not None and expiry.tzinfo is None:
        expiry = expiry.replace(tzinfo=timezone.utc)

    conn = db.query(GmailConnection).filter(GmailConnection.user_id == user.id).first()
    enc_access = encrypt_secret(creds.token)
    enc_refresh = encrypt_secret(creds.refresh_token) if creds.refresh_token else None

    if conn is None:
        conn = GmailConnection(
            user_id=user.id,
            gmail_email=gmail_email,
            encrypted_access_token=enc_access,
            encrypted_refresh_token=enc_refresh,
            token_expiry=expiry,
            scopes=granted_scopes,
            status="connected",
        )
        db.add(conn)
    else:
        conn.gmail_email = gmail_email
        conn.encrypted_access_token = enc_access
        if enc_refresh:
            conn.encrypted_refresh_token = enc_refresh
        conn.token_expiry = expiry
        conn.scopes = granted_scopes
        conn.status = "connected"

    db.commit()
    db.refresh(conn)
    logger.info("Connected Gmail account for user_id=%s.", user.id)
    return user, conn


def get_gmail_status(db: Session, user: User) -> dict[str, Any]:
    """Return safe Gmail connection status without exposing any tokens or secrets."""
    oauth_ok = is_gmail_oauth_configured()
    conn = db.query(GmailConnection).filter(GmailConnection.user_id == user.id).first()
    if conn is None or conn.status != "connected":
        status_val = conn.status if conn else "disconnected"
        msg = (
            "Gmail authorization expired or was revoked. Please reconnect."
            if status_val in ("revoked", "expired")
            else "Connect your Google account to send explicitly approved emails."
        )
        return {
            "connected": False,
            "gmail_email": conn.gmail_email if conn else None,
            "status": status_val,
            "scopes": list(conn.scopes or []) if conn else [],
            "account_matches_login": False,
            "oauth_configured": oauth_ok,
            "message": msg,
        }

    matches = conn.gmail_email.lower() == user.email.lower()
    return {
        "connected": matches,
        "gmail_email": conn.gmail_email,
        "status": conn.status,
        "scopes": list(conn.scopes or []),
        "account_matches_login": matches,
        "oauth_configured": oauth_ok,
        "message": (
            f"Connected as {conn.gmail_email}"
            if matches
            else "Connected Google email does not match your AgentX account."
        ),
    }


def disconnect_gmail(db: Session, user_id: int) -> bool:
    """Disconnect and revoke locally stored Gmail OAuth tokens for `user_id`."""
    conn = db.query(GmailConnection).filter(GmailConnection.user_id == user_id).first()
    if conn is None:
        return False
    conn.status = "revoked"
    conn.encrypted_access_token = ""
    conn.encrypted_refresh_token = None
    conn.token_expiry = None
    db.commit()
    logger.info("Disconnected Gmail tokens for user_id=%s.", user_id)
    return True


def get_valid_gmail_credentials(
    db: Session,
    user: User,
    *,
    refresh_transport_factory=GoogleAuthRequest,
) -> tuple[GmailConnection, Credentials]:
    """
    Load decrypted Gmail OAuth credentials for `user`, refreshing expired access
    tokens cleanly and handling revoked grants safely.
    """
    conn = db.query(GmailConnection).filter(GmailConnection.user_id == user.id).first()
    if conn is None or conn.status != "connected" or not conn.encrypted_access_token:
        raise PermissionError("Gmail account is not connected for this user.")

    if conn.gmail_email.lower() != user.email.lower():
        raise PermissionError(
            "Connected Gmail account does not match your AgentX login email."
        )

    cfg = _get_gmail_oauth_settings()
    access_token = decrypt_secret(conn.encrypted_access_token)
    refresh_token = decrypt_secret(conn.encrypted_refresh_token) if conn.encrypted_refresh_token else None

    expiry_naive: datetime | None = None
    if conn.token_expiry is not None:
        expiry_utc = (
            conn.token_expiry.astimezone(timezone.utc)
            if conn.token_expiry.tzinfo is not None
            else conn.token_expiry.replace(tzinfo=timezone.utc)
        )
        expiry_naive = expiry_utc.replace(tzinfo=None)

    creds = Credentials(
        token=access_token,
        refresh_token=refresh_token,
        token_uri="https://oauth2.googleapis.com/token",
        client_id=cfg["client_id"],
        client_secret=cfg["client_secret"],
        scopes=list(conn.scopes or GMAIL_SCOPES),
        expiry=expiry_naive,
    )

    needs_refresh = bool(creds.expired) or (
        expiry_naive is not None
        and expiry_naive <= (datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=60))
    )

    if needs_refresh:
        if not refresh_token:
            conn.status = "expired"
            db.commit()
            raise PermissionError(
                "Gmail access token expired and no refresh token is available. Please reconnect Gmail."
            )
        try:
            creds.refresh(refresh_transport_factory())
        except RefreshError as exc:
            conn.status = "revoked"
            conn.encrypted_access_token = ""
            conn.encrypted_refresh_token = None
            db.commit()
            raise PermissionError(
                "Gmail authorization was revoked or expired. Please reconnect your Gmail account."
            ) from exc

        conn.encrypted_access_token = encrypt_secret(creds.token)
        new_expiry = creds.expiry
        if new_expiry is not None and new_expiry.tzinfo is None:
            new_expiry = new_expiry.replace(tzinfo=timezone.utc)
        conn.token_expiry = new_expiry
        conn.status = "connected"
        db.commit()
        db.refresh(conn)
        logger.info("Refreshed Gmail OAuth access token for user_id=%s.", user.id)

    return conn, creds


def validate_email_list(raw_emails: str, *, required: bool = False) -> str:
    """Validate one email or a comma-separated list of email addresses."""
    cleaned_raw = (raw_emails or "").strip()
    if not cleaned_raw:
        if required:
            raise ValueError("Recipient email address is required.")
        return ""

    parts = [p.strip() for p in cleaned_raw.split(",") if p.strip()]
    if not parts:
        if required:
            raise ValueError("Recipient email address is required.")
        return ""

    for addr in parts:
        if not EMAIL_ADDRESS_RE.match(addr):
            raise ValueError(f"Invalid email address: '{addr}'.")
    return ", ".join(parts)


def compute_email_approval_hash(
    *,
    recipient_email: str,
    cc_emails: str,
    bcc_emails: str,
    subject: str,
    body: str,
) -> str:
    """Compute SHA-256 hash binding approval to the exact recipient/headers/body."""
    canonical = json.dumps(
        [
            (recipient_email or "").strip().lower(),
            (cc_emails or "").strip().lower(),
            (bcc_emails or "").strip().lower(),
            (subject or "").strip(),
            (body or "").strip(),
        ],
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _get_task_attachment(
    db: Session | None,
    draft: EmailDraft,
) -> tuple[str, Any] | None:
    """Return `(filename, path)` for the latest Excel report belonging to `draft.task_id`, if present."""
    if db is None or not draft.task_id:
        return None
    report = (
        db.query(Report)
        .filter(Report.task_id == draft.task_id, Report.user_id == draft.user_id)
        .order_by(Report.created_at.desc(), Report.id.desc())
        .first()
    )
    if report is None:
        return None
    try:
        file_path = resolve_report_file_path(draft.user_id, report.relative_path)
    except ValueError:
        return None
    if not file_path.exists() or not file_path.is_file():
        return None
    return report.filename, file_path


def serialize_email_draft(
    draft: EmailDraft,
    db: Session | None = None,
    *,
    attachment_filename: str | None = None,
) -> dict[str, Any]:
    """Serialize an EmailDraft into a safe API payload without tokens."""
    expected_hash = compute_email_approval_hash(
        recipient_email=draft.recipient_email,
        cc_emails=draft.cc_emails,
        bcc_emails=draft.bcc_emails,
        subject=draft.subject,
        body=draft.body,
    )
    is_approved = (
        draft.status == "approved"
        and bool(draft.approval_hash)
        and draft.approval_hash == expected_hash
    )
    resolved_attachment = attachment_filename
    if resolved_attachment is None and db is not None and draft.task_id:
        found = _get_task_attachment(db, draft)
        if found is not None:
            resolved_attachment = found[0]
    delivery_note = ""
    if draft.status == "sent":
        delivery_note = (
            "Accepted by Gmail API for sending. Acceptance by Gmail confirms transmission to Google's servers, "
            "not guaranteed recipient inbox placement."
        )
    elif draft.status == "failed":
        delivery_note = draft.error_message or "Gmail API failed to accept message."

    return {
        "id": draft.id,
        "user_id": draft.user_id,
        "task_id": draft.task_id,
        "company_name": draft.company_name,
        "recipient_email": draft.recipient_email,
        "cc_emails": draft.cc_emails,
        "bcc_emails": draft.bcc_emails,
        "subject": draft.subject,
        "body": draft.body,
        "selection_reason": draft.selection_reason,
        "source_url": draft.source_url,
        "status": draft.status,
        "is_approved": is_approved,
        "gmail_message_id": draft.gmail_message_id,
        "gmail_thread_id": draft.gmail_thread_id,
        "error_message": draft.error_message,
        "created_at": draft.created_at,
        "updated_at": draft.updated_at,
        "approved_at": draft.approved_at,
        "sent_at": draft.sent_at,
        "delivery_note": delivery_note,
        "attachment_filename": resolved_attachment,
    }


def create_email_draft(
    db: Session,
    *,
    user_id: int,
    task_id: int | None = None,
    company_name: str = "",
    recipient_email: str = "",
    cc_emails: str = "",
    bcc_emails: str = "",
    subject: str,
    body: str,
    selection_reason: str = "",
    source_url: str = "",
) -> EmailDraft:
    """Create an editable EmailDraft (starts unapproved in `draft` status)."""
    valid_to = validate_email_list(recipient_email, required=False)
    valid_cc = validate_email_list(cc_emails, required=False)
    valid_bcc = validate_email_list(bcc_emails, required=False)
    clean_subj = subject.strip()
    clean_body = body.strip()
    if not clean_subj or not clean_body:
        raise ValueError("Email subject and body cannot be empty.")

    draft = EmailDraft(
        user_id=user_id,
        task_id=task_id,
        company_name=company_name.strip()[:255],
        recipient_email=valid_to[:320],
        cc_emails=valid_cc[:500],
        bcc_emails=valid_bcc[:500],
        subject=clean_subj[:300],
        body=clean_body[:10000],
        selection_reason=selection_reason.strip()[:1000],
        source_url=source_url.strip()[:500],
        status="draft",
        approval_hash=None,
        approved_at=None,
    )
    db.add(draft)
    db.commit()
    db.refresh(draft)
    return draft


def list_user_email_drafts(db: Session, user_id: int) -> list[EmailDraft]:
    """List drafts and email sending history owned strictly by `user_id`."""
    return (
        db.query(EmailDraft)
        .filter(EmailDraft.user_id == user_id)
        .order_by(EmailDraft.created_at.desc(), EmailDraft.id.desc())
        .all()
    )


def get_user_email_draft(db: Session, user_id: int, draft_id: int) -> EmailDraft | None:
    """Fetch a single EmailDraft only if owned by `user_id`."""
    return (
        db.query(EmailDraft)
        .filter(EmailDraft.id == draft_id, EmailDraft.user_id == user_id)
        .first()
    )


def update_email_draft(
    db: Session,
    *,
    user_id: int,
    draft_id: int,
    updates: dict[str, Any],
) -> EmailDraft | None:
    """
    Edit a draft's recipient/CC/BCC/subject/body.
    CRITICAL: Any content edit immediately invalidates any prior approval.
    """
    draft = get_user_email_draft(db, user_id, draft_id)
    if draft is None:
        return None
    if draft.status in ("sent", "sending"):
        raise ValueError("Sent emails cannot be edited.")

    changed_sensitive_field = False
    if "company_name" in updates and updates["company_name"] is not None:
        draft.company_name = str(updates["company_name"]).strip()[:255]
    if "recipient_email" in updates and updates["recipient_email"] is not None:
        new_to = validate_email_list(str(updates["recipient_email"]), required=False)
        if new_to != draft.recipient_email:
            changed_sensitive_field = True
        draft.recipient_email = new_to[:320]
    if "cc_emails" in updates and updates["cc_emails"] is not None:
        new_cc = validate_email_list(str(updates["cc_emails"]), required=False)
        if new_cc != draft.cc_emails:
            changed_sensitive_field = True
        draft.cc_emails = new_cc[:500]
    if "bcc_emails" in updates and updates["bcc_emails"] is not None:
        new_bcc = validate_email_list(str(updates["bcc_emails"]), required=False)
        if new_bcc != draft.bcc_emails:
            changed_sensitive_field = True
        draft.bcc_emails = new_bcc[:500]
    if "subject" in updates and updates["subject"] is not None:
        new_subj = str(updates["subject"]).strip()[:300]
        if not new_subj:
            raise ValueError("Email subject cannot be empty.")
        if new_subj != draft.subject:
            changed_sensitive_field = True
        draft.subject = new_subj
    if "body" in updates and updates["body"] is not None:
        new_body = str(updates["body"]).strip()[:10000]
        if not new_body:
            raise ValueError("Email body cannot be empty.")
        if new_body != draft.body:
            changed_sensitive_field = True
        draft.body = new_body

    if changed_sensitive_field or draft.status in ("approved", "failed", "discarded"):
        draft.status = "draft"
        draft.approval_hash = None
        draft.approved_at = None
        draft.error_message = None

    db.commit()
    db.refresh(draft)
    return draft


def approve_email_draft(db: Session, *, user_id: int, draft_id: int) -> EmailDraft | None:
    """Explicitly approve the exact current recipient, CC, BCC, subject, and body."""
    draft = (
        db.query(EmailDraft)
        .filter(EmailDraft.id == draft_id, EmailDraft.user_id == user_id)
        .with_for_update()
        .first()
    )
    if draft is None:
        return None
    if draft.status in ("sent", "sending"):
        raise ValueError("This email has already been sent.")
    if draft.status == "discarded":
        raise ValueError("Discarded drafts cannot be approved.")

    validate_email_list(draft.recipient_email, required=True)
    validate_email_list(draft.cc_emails, required=False)
    validate_email_list(draft.bcc_emails, required=False)
    if not draft.subject.strip() or not draft.body.strip():
        raise ValueError("Email subject and body must be non-empty before approval.")

    draft.approval_hash = compute_email_approval_hash(
        recipient_email=draft.recipient_email,
        cc_emails=draft.cc_emails,
        bcc_emails=draft.bcc_emails,
        subject=draft.subject,
        body=draft.body,
    )
    draft.status = "approved"
    draft.approved_at = datetime.now(timezone.utc)
    draft.error_message = None
    db.commit()
    db.refresh(draft)
    logger.info("Explicit email approval saved for draft_id=%s (user_id=%s).", draft.id, user_id)
    return draft


def _sync_task_status_for_draft(db: Session, draft: EmailDraft, action: str) -> None:
    """Update parent Task status and step log when a task email draft is sent or discarded."""
    if not draft.task_id:
        return
    task = db.query(Task).filter(Task.id == draft.task_id, Task.user_id == draft.user_id).first()
    if task is None:
        return

    remaining_pending_drafts = (
        db.query(EmailDraft)
        .filter(
            EmailDraft.task_id == draft.task_id,
            EmailDraft.user_id == draft.user_id,
            EmailDraft.status.in_(["draft", "approved"]),
        )
        .count()
    )
    remaining_pending_approvals = (
        db.query(TaskApproval)
        .filter(
            TaskApproval.task_id == draft.task_id,
            TaskApproval.user_id == draft.user_id,
            TaskApproval.status == "pending",
        )
        .count()
    )
    existing_steps = (
        db.query(TaskStep)
        .filter(TaskStep.task_id == task.id)
        .order_by(TaskStep.step_number.asc())
        .all()
    )
    next_step_num = (existing_steps[-1].step_number + 1) if existing_steps else 1

    if action == "sent":
        db.add(
            TaskStep(
                task_id=task.id,
                step_number=next_step_num,
                description=f"Sent approved email to {draft.recipient_email}",
                status="completed",
                result=f"Approved and sent via Gmail API (Message ID: {draft.gmail_message_id}).",
            )
        )
        if remaining_pending_drafts == 0 and remaining_pending_approvals == 0:
            for prior_step in existing_steps:
                if prior_step.status in ("approval_required", "in_progress", "pending"):
                    prior_step.status = "completed"
            task.status = "completed"
    elif action == "discarded":
        db.add(
            TaskStep(
                task_id=task.id,
                step_number=next_step_num,
                description="Email draft discarded by user",
                status="rejected",
                result="User discarded the email draft; no email was sent.",
            )
        )
        if (
            remaining_pending_drafts == 0
            and remaining_pending_approvals == 0
            and task.status == "approval_required"
        ):
            sent_count = (
                db.query(EmailDraft)
                .filter(
                    EmailDraft.task_id == draft.task_id,
                    EmailDraft.user_id == draft.user_id,
                    EmailDraft.status == "sent",
                )
                .count()
            )
            resolved_task_status = "completed" if sent_count > 0 else "rejected"
            for prior_step in existing_steps:
                if prior_step.status in ("approval_required", "in_progress", "pending"):
                    prior_step.status = resolved_task_status
            task.status = resolved_task_status
    db.commit()


def discard_email_draft(db: Session, *, user_id: int, draft_id: int) -> EmailDraft | None:
    """Discard an unsent email draft."""
    draft = get_user_email_draft(db, user_id, draft_id)
    if draft is None:
        return None
    if draft.status in ("sent", "sending"):
        raise ValueError("Sent emails cannot be discarded.")
    draft.status = "discarded"
    draft.approval_hash = None
    draft.approved_at = None
    db.commit()
    _sync_task_status_for_draft(db, draft, "discarded")
    db.refresh(draft)
    return draft


def delete_email_draft(db: Session, *, user_id: int, draft_id: int) -> bool:
    """Delete a user-owned email draft/history row permanently.

    Pending drafts are first discarded so the parent task status stays in sync.
    Emails that are currently sending cannot be deleted.
    """
    draft = get_user_email_draft(db, user_id, draft_id)
    if draft is None:
        return False
    if draft.status == "sending":
        raise ValueError("This email is currently sending and cannot be deleted.")

    if draft.status in ("draft", "approved"):
        draft.status = "discarded"
        draft.approval_hash = None
        draft.approved_at = None
        db.commit()
        _sync_task_status_for_draft(db, draft, "discarded")
        db.refresh(draft)

    db.delete(draft)
    db.commit()
    logger.info("Deleted email draft_id=%s for user_id=%s.", draft_id, user_id)
    return True


def send_approved_email(
    db: Session,
    *,
    user: User,
    draft_id: int,
    gmail_service_factory=None,
    refresh_transport_factory=GoogleAuthRequest,
) -> EmailDraft | None:
    """
    Send an explicitly approved email using the user's connected Gmail account.

    Enforces:
    - Row-level lock preventing duplicate/replayed sends.
    - Explicit approval + SHA-256 hash verification against current fields.
    - Validated recipient/CC/BCC addresses.
    - Confirmed Gmail API response before marking `sent`.
    """
    draft = (
        db.query(EmailDraft)
        .filter(EmailDraft.id == draft_id, EmailDraft.user_id == user.id)
        .with_for_update()
        .first()
    )
    if draft is None:
        return None

    if draft.status in ("sent", "sending"):
        raise LookupError("This email has already been sent or is currently sending.")
    if draft.status != "approved":
        raise PermissionError(
            "Explicit user confirmation is required before sending an email."
        )

    expected_hash = compute_email_approval_hash(
        recipient_email=draft.recipient_email,
        cc_emails=draft.cc_emails,
        bcc_emails=draft.bcc_emails,
        subject=draft.subject,
        body=draft.body,
    )
    if not draft.approval_hash or draft.approval_hash != expected_hash:
        draft.status = "draft"
        draft.approval_hash = None
        draft.approved_at = None
        db.commit()
        raise PermissionError(
            "Email contents changed after approval. Please review and approve again."
        )

    valid_to = validate_email_list(draft.recipient_email, required=True)
    valid_cc = validate_email_list(draft.cc_emails, required=False)
    valid_bcc = validate_email_list(draft.bcc_emails, required=False)

    conn, creds = get_valid_gmail_credentials(
        db,
        user,
        refresh_transport_factory=refresh_transport_factory,
    )

    draft.status = "sending"
    db.commit()

    try:
        mime_msg = EmailMessage()
        mime_msg["From"] = conn.gmail_email
        mime_msg["To"] = valid_to
        if valid_cc:
            mime_msg["Cc"] = valid_cc
        if valid_bcc:
            mime_msg["Bcc"] = valid_bcc
        mime_msg["Subject"] = draft.subject
        mime_msg.set_content(draft.body)

        attachment = _get_task_attachment(db, draft)
        if attachment is not None:
            attachment_name, attachment_path = attachment
            mime_msg.add_attachment(
                attachment_path.read_bytes(),
                maintype="application",
                subtype="vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                filename=attachment_name,
            )
            logger.info(
                "Attached Excel report '%s' to outgoing draft_id=%s (user_id=%s).",
                attachment_name,
                draft.id,
                user.id,
            )

        raw_b64 = base64.urlsafe_b64encode(mime_msg.as_bytes()).decode("utf-8")

        service = (
            gmail_service_factory(creds)
            if gmail_service_factory is not None
            else build("gmail", "v1", credentials=creds, cache_discovery=False)
        )
        api_resp = (
            service.users()
            .messages()
            .send(userId="me", body={"raw": raw_b64})
            .execute()
        )
        msg_id = str((api_resp or {}).get("id") or "").strip()
        if not msg_id:
            raise RuntimeError("Gmail API did not return a confirmed message ID.")

        draft.status = "sent"
        draft.gmail_message_id = msg_id
        draft.gmail_thread_id = str((api_resp or {}).get("threadId") or "") or None
        draft.sent_at = datetime.now(timezone.utc)
        draft.error_message = None
        db.commit()
        _sync_task_status_for_draft(db, draft, "sent")
        db.refresh(draft)
        logger.info(
            "Email sent via Gmail API for draft_id=%s (user_id=%s, gmail_message_id=%s).",
            draft.id,
            user.id,
            msg_id,
        )
        return draft
    except HttpError as exc:
        err_text = f"Gmail API error (status {getattr(exc.resp, 'status', 'unknown')})."
        draft.status = "failed"
        draft.error_message = err_text
        db.commit()
        db.refresh(draft)
        logger.warning("Gmail API send failed for draft_id=%s: %s", draft.id, err_text)
        raise RuntimeError(err_text) from exc
    except Exception as exc:
        err_text = f"Email send failed: {exc}"
        draft.status = "failed"
        draft.error_message = err_text[:1000]
        db.commit()
        db.refresh(draft)
        logger.error("Unexpected Gmail send error for draft_id=%s (%s).", draft.id, type(exc).__name__)
        raise RuntimeError(err_text) from exc


def approve_and_send_email_draft(
    db: Session,
    *,
    user: User,
    draft_id: int,
    updates: dict[str, Any] | None = None,
    gmail_service_factory=None,
    refresh_transport_factory=GoogleAuthRequest,
) -> EmailDraft | None:
    """
    One-step user confirmation: optionally save inline edits, lock SHA-256
    `approval_hash`, and immediately send via the user's connected Gmail API
    (automatically attaching the task's Excel `.xlsx` report if one exists).
    """
    existing = get_user_email_draft(db, user.id, draft_id)
    if existing is None:
        return None
    if existing.status in ("sent", "sending"):
        raise LookupError("This email has already been sent or is currently sending.")

    if updates:
        updated = update_email_draft(
            db,
            user_id=user.id,
            draft_id=draft_id,
            updates=updates,
        )
        if updated is None:
            return None

    approved = approve_email_draft(db, user_id=user.id, draft_id=draft_id)
    if approved is None:
        return None

    return send_approved_email(
        db,
        user=user,
        draft_id=draft_id,
        gmail_service_factory=gmail_service_factory,
        refresh_transport_factory=refresh_transport_factory,
    )


_PLACEHOLDER_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\[\s*your\s*(?:full\s*)?name\s*\]", re.IGNORECASE), "__SENDER__"),
    (re.compile(r"\[\s*(?:recipient'?s?|recipient|hir\w*\s*manager'?s?|manager'?s?|sir/madam'?s?)?\s*name\s*\]", re.IGNORECASE), "Sir/Madam"),
    (re.compile(r"\[\s*(?:current\s+|today'?s\s+)?date\s*\]", re.IGNORECASE), "__DATE__"),
    (re.compile(r"\[\s*(?:your\s+)?(?:position|designation|title|phone|contact|email|address|signature)\s*\]", re.IGNORECASE), ""),
    (re.compile(r"\[\s*(?:company|organization|organisation|college|university|institution)(?:'?s?)?(?:\s*name)?\s*\]", re.IGNORECASE), ""),
]


def _clean_email_placeholders(text: str, sender_name: str) -> str:
    """Remove prompt-style placeholders (e.g. [Recipient's Name]) from LLM email text."""
    if not text:
        return text
    today = datetime.now().strftime("%B %d, %Y")
    cleaned = str(text)
    for pattern, replacement in _PLACEHOLDER_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = cleaned.replace("__SENDER__", sender_name or "AgentX User").replace("__DATE__", today)
    # Tidy spacing left behind by removed placeholders (e.g. "Dear ," -> "Dear Sir/Madam,").
    cleaned = re.sub(r"[ \t]+,", ",", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"Dear\s*,", "Dear Sir/Madam,", cleaned)
    return cleaned


def recommend_and_generate_email_drafts(
    db: Session,
    *,
    user_id: int,
    task_id: int | None,
    task_description: str,
    extracted_records: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    user_memories: list[dict[str, Any]] | None = None,
    sender_name: str = "AgentX User",
    attachment_filename: str | None = None,
    report_title: str | None = None,
) -> list[EmailDraft]:
    """
    Use Qwen 2.5 7B to recommend recipients from VERIFIED emails observed in page
    observations/records and save editable `EmailDraft` entries (NEVER auto-sent).

    Never invents email addresses or fabricates user qualifications.
    """
    observed_chunks = [
        obs.get("content", "")
        for obs in observations
        if obs.get("success") and obs.get("content")
    ]
    combined_observed_text = "\n".join(observed_chunks) + "\n" + json.dumps(
        extracted_records, ensure_ascii=False
    )
    observed_emails = extract_verified_emails_from_text(combined_observed_text)
    prompt_emails = extract_verified_emails_from_text(task_description)
    verified_emails: list[str] = []
    for email_addr in prompt_emails + observed_emails:
        if email_addr.lower() not in {e.lower() for e in verified_emails}:
            verified_emails.append(email_addr)
    verified_email_set = {e.lower(): e for e in verified_emails}

    base_url, model_name = ensure_ollama_config()
    llm = ChatOllama(
        model=model_name,
        base_url=base_url,
        temperature=0.2,
        format="json",
        num_predict=512,
    )

    is_research_email = bool(extracted_records or observed_chunks)
    if is_research_email:
        if attachment_filename:
            report_label = f"'{report_title}'" if report_title else f"'{attachment_filename}'"
            report_instruction = (
                f"- An Excel report {report_label} (file '{attachment_filename}') is attached automatically.\n"
                "- The subject and body MUST describe ONLY this report and the data in `extracted_records` "
                "(its title, column names and values).\n"
                "- NEVER mention anything that is not in `extracted_records` or `report_title` "
                "(for example assignments, deadlines, fees, links, events, or other pages).\n"
                "- Describe the report using the actual column names and values in `extracted_records`. "
                "If those columns are not about assignments or deadlines, do not write about them.\n"
                "- Say clearly that the Excel report is attached. Keep the body short (4-8 lines).\n"
            )
        else:
            report_instruction = (
                "- No file is attached. Summarize ONLY the key findings present in `extracted_records`; "
                "never add topics that are not there.\n"
                "- Do NOT mention an attached file when nothing is attached.\n"
            )
        system_prompt = (
            "You are AgentX's Email & Outreach Drafter.\n"
            "Prepare 1 to 3 personalized email drafts based strictly on the task, observed research records, "
            "and verified contact emails found on visited pages or explicitly given in the task.\n"
            "STRICT RULES:\n"
            "- If explicit recipient email(s) are provided in the task prompt (such as sending a report to someone), write 1 clear summary email addressed to that exact recipient.\n"
            "- ONLY use `recipient_email` values present in `verified_observed_emails`.\n"
            "- NEVER invent or guess an email address! If no verified email exists in `verified_observed_emails`, set `recipient_email` to \"\" and explain honestly in `selection_reason`.\n"
            + report_instruction
            +             "- Write the greeting as 'Hello,' or 'Dear Sir/Madam,'. NEVER use placeholders like [Recipient's Name], [Name], [Your Name], [Date] or [Company].\n"
            "- Use `current_date` if a date is needed.\n"
            "- Do NOT add short names, initials or abbreviations of the website or college that are not in `report_title` or `extracted_records`.\n"
            "- Sign the body with `sender_name`.\n"
            "- Keep the tone professional, polite, and concise.\n"
            "- NEVER fabricate user degrees, resumes, companies worked at, or fake achievements; use only `sender_name` and `user_context`.\n"
            "Respond ONLY with valid JSON:\n"
            '{"drafts": [{"company_name": "...", "recipient_email": "", "cc_emails": "", "bcc_emails": "", "subject": "...", "body": "...", "selection_reason": "...", "source_url": "..."}]}'
        )
    else:
        system_prompt = (
            "You are AgentX's Personal Email Writer.\n"
            "Write 1 clean, ready-to-send email matching the user's exact request (for example: leave application, meeting request, follow-up, or custom note).\n"
            "STRICT RULES:\n"
            "- Set `recipient_email` to the email address from `verified_observed_emails` (or \"\" if none provided).\n"
            "- Write a clear, concise Subject line and a polite, realistic email body signed with `sender_name` (and relevant preferences from `user_context` if applicable).\n"
            "- Write the greeting as 'Hello,' or 'Dear Sir/Madam,'. NEVER use placeholders like [Recipient's Name], [Name], [Your Name], [Date] or [Company].\n"
            "- Use `current_date` if a date is needed.\n"
            "- Do NOT mention an attached file (no report is attached).\n"
            "- Keep the tone professional, polite, and concise.\n"
            "- NEVER mention websites or research when the user simply asked to write/send an email.\n"
            "- Set `company_name` to a short label describing the email topic (e.g. 'Leave Request' or recipient organization if known) and `selection_reason` briefly explaining why this recipient was selected.\n"
            "Respond ONLY with valid JSON:\n"
            '{"drafts": [{"company_name": "...", "recipient_email": "", "cc_emails": "", "bcc_emails": "", "subject": "...", "body": "...", "selection_reason": "...", "source_url": "..."}]}'
        )
    user_prompt = json.dumps(
        {
            "task": task_description,
            "current_date": datetime.now().strftime("%A, %B %d, %Y"),
            "sender_name": sender_name,
            "user_context": [m.get("memory", "") for m in (user_memories or [])],
            "verified_observed_emails": verified_emails,
            "attached_excel_report": attachment_filename or "",
            "report_title": report_title or "",
            "extracted_records": extracted_records[:10],
        },
        ensure_ascii=False,
    )

    parsed_drafts: list[GeneratedEmailItemSchema] = []
    try:
        res = llm.invoke(
            [
                SystemMessage(content=system_prompt),
                HumanMessage(content=user_prompt),
            ]
        )
        raw = res.content if isinstance(res.content, str) else str(res.content)
        parsed = GeneratedEmailsListSchema.model_validate(
            json.loads(_strip_code_fences(raw))
        )
        parsed_drafts = parsed.drafts[:3]
    except Exception as exc:
        logger.warning("Email draft LLM fallback used (%s).", type(exc).__name__)

    if not parsed_drafts:
        source_url = ""
        for rec in extracted_records:
            if rec.get("source_url"):
                source_url = str(rec["source_url"])
                break
        first_email = prompt_emails[0] if prompt_emails else (verified_emails[0] if verified_emails else "")
        if prompt_emails and first_email in prompt_emails:
            reason = f"Explicit recipient '{first_email}' specified in user task prompt."
        elif first_email:
            reason = f"Found publicly visible contact email '{first_email}' on visited page."
        else:
            reason = "No verified contact email address was found on the researched web pages; please enter a recipient email before sending."
        if is_research_email:
            if attachment_filename:
                report_label = (report_title or "Requested Report").strip()
                fallback_company = report_label[:60]
                fallback_subject = f"{report_label} - Excel Report Attached"
                columns: list[str] = []
                for rec in extracted_records:
                    for key in rec.keys():
                        key_text = str(key)
                        if key_text.lower() not in {"source_url", "row_number"} and key_text not in columns:
                            columns.append(key_text)
                    if columns:
                        break
                fallback_body = (
                    f"Dear Sir/Madam,\n\n"
                    f"Please find attached the Excel report '{attachment_filename}' for {report_label}.\n"
                    + (f"The report has these fields: {', '.join(columns[:10])}.\n" if columns else "")
                    + f"\nBest regards,\n{sender_name}"
                )
            else:
                fallback_company = "Request Summary"
                fallback_subject = f"Regarding: {task_description[:80]}"
                fallback_body = (
                    f"Dear Sir/Madam,\n\n"
                    f"I am writing regarding the following request: {task_description}.\n"
                    f"Please share the details I asked for.\n\n"
                    f"Best regards,\n{sender_name}"
                )
        else:
            fallback_company = "Direct Email"
            fallback_subject = (
                "Leave Application"
                if "leave" in task_description.lower()
                else f"Message regarding: {task_description[:80]}"
            )
            fallback_body = (
                (
                    f"Dear Sir/Madam,\n\n"
                    f"I am writing to formally request leave as noted in my schedule. Please let me know if you need any further details.\n\n"
                    f"Thank you,\n{sender_name}"
                )
                if "leave" in task_description.lower()
                else (
                    f"Hello,\n\n"
                    f"I am writing regarding: {task_description}.\n\n"
                    f"Best regards,\n{sender_name}"
                )
            )
        parsed_drafts = [
            GeneratedEmailItemSchema(
                company_name=fallback_company,
                recipient_email=first_email,
                subject=fallback_subject,
                body=fallback_body,
                selection_reason=reason,
                source_url=source_url,
            )
        ]

    saved: list[EmailDraft] = []
    for item in parsed_drafts:
        candidate_email = (item.recipient_email or "").strip()
        if candidate_email.lower() in verified_email_set:
            final_recipient = verified_email_set[candidate_email.lower()]
            final_reason = item.selection_reason or "Selected from verified observed contact emails."
        elif prompt_emails:
            final_recipient = prompt_emails[0]
            final_reason = (
                f"Using user-specified recipient '{final_recipient}' from task instructions."
            )
        else:
            final_recipient = ""
            extra = (
                "No verified contact email was found on the visited pages (guessed addresses are never used)."
                if not verified_emails
                else f"Please choose or confirm the recipient from verified contacts: {', '.join(verified_emails[:3])}."
            )
            final_reason = f"{item.selection_reason} {extra}".strip()

        draft_subject = _clean_email_placeholders(item.subject, sender_name)
        draft_body = _clean_email_placeholders(item.body, sender_name)
        if attachment_filename and report_title:
            # Keep the subject equal to the report title so it always matches the file.
            draft_subject = report_title
        draft = create_email_draft(
            db,
            user_id=user_id,
            task_id=task_id,
            company_name=item.company_name,
            recipient_email=final_recipient,
            cc_emails="",
            bcc_emails="",
            subject=draft_subject,
            body=draft_body,
            selection_reason=final_reason,
            source_url=item.source_url,
        )
        saved.append(draft)

    logger.info(
        "Created %d editable EmailDraft(s) for task_id=%s (auto_sent=0).",
        len(saved),
        task_id,
    )
    return saved
