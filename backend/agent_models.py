"""
SQLAlchemy ORM models for AgentX task execution, conversations, memory, and reports.

Reuses the shared `Base` from `database.py` so all AgentX tables live inside
the existing PostgreSQL database (`google_login`) and link back to `users.id`.
"""

from sqlalchemy import Boolean, JSON, Column, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import relationship

from database import Base


class Task(Base):
    """Represents an autonomous task requested by a user."""

    __tablename__ = "tasks"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    task_description = Column(Text, nullable=False)
    status = Column(
        String(50),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    user = relationship("User", foreign_keys=[user_id])
    steps = relationship(
        "TaskStep",
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="TaskStep.step_number",
    )
    reports = relationship(
        "Report",
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="Report.created_at.desc()",
    )
    approvals = relationship(
        "TaskApproval",
        back_populates="task",
        cascade="all, delete-orphan",
        order_by="TaskApproval.requested_at.desc()",
    )
    email_drafts = relationship(
        "EmailDraft",
        back_populates="task",
        order_by="EmailDraft.created_at.desc()",
    )


class TaskCredential(Base):
    """Stores encrypted login credentials for a task, separate from its plain description."""

    __tablename__ = "task_credentials"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(
        Integer,
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    encrypted_payload = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )


class TaskStep(Base):
    """Represents an individual execution step within an AgentX task."""

    __tablename__ = "task_steps"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(
        Integer,
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    step_number = Column(Integer, nullable=False)
    description = Column(Text, nullable=False)
    status = Column(
        String(50),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    result = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    task = relationship("Task", back_populates="steps")


class Conversation(Base):
    """Represents a conversation thread associated with a user."""

    __tablename__ = "conversations"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    thread_id = Column(String(255), unique=True, index=True, nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("User", foreign_keys=[user_id])
    messages = relationship(
        "ChatMessage",
        back_populates="conversation",
        cascade="all, delete-orphan",
        order_by="ChatMessage.created_at",
    )


class ChatMessage(Base):
    """Represents a single message inside an AgentX conversation thread."""

    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(
        Integer,
        ForeignKey("conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    role = Column(String(50), nullable=False)
    content = Column(Text, nullable=False)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    conversation = relationship("Conversation", back_populates="messages")


class Memory(Base):
    """Represents a long-term memory item stored for a specific user."""

    __tablename__ = "memories"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    memory = Column(Text, nullable=False)
    category = Column(
        String(100),
        nullable=False,
        default="general",
        server_default="general",
        index=True,
    )
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("User", foreign_keys=[user_id])


class Report(Base):
    """Represents metadata for a generated Excel (.xlsx) report owned by a user."""

    __tablename__ = "reports"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    task_id = Column(
        Integer,
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    title = Column(String(255), nullable=False)
    filename = Column(String(255), nullable=False)
    relative_path = Column(String(500), nullable=False)
    row_count = Column(Integer, nullable=False, default=0)
    column_count = Column(Integer, nullable=False, default=0)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("User", foreign_keys=[user_id])
    task = relationship("Task", back_populates="reports")


class TaskApproval(Base):
    """Represents a Human-in-the-Loop approval request for a sensitive agent action."""

    __tablename__ = "task_approvals"

    id = Column(Integer, primary_key=True, index=True)
    task_id = Column(
        Integer,
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    action_name = Column(String(120), nullable=False)
    action_description = Column(Text, nullable=False)
    action_arguments = Column(JSON, nullable=False, default=dict)
    status = Column(
        String(30),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    requested_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    decided_at = Column(DateTime(timezone=True), nullable=True)
    decision_reason = Column(Text, nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    task = relationship("Task", back_populates="approvals")


class UploadedDocument(Base):
    """Stores metadata and extracted intelligence for user-uploaded documents."""

    __tablename__ = "uploaded_documents"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    original_filename = Column(String(255), nullable=False)
    relative_path = Column(String(500), nullable=False)
    file_type = Column(String(20), nullable=False, index=True)
    file_size_bytes = Column(Integer, nullable=False)
    summary = Column(Text, nullable=False, default="")
    extracted_text = Column(Text, nullable=False, default="")
    structured_tables = Column(JSON, nullable=False, default=list)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("User", foreign_keys=[user_id])


class GmailConnection(Base):
    """Stores encrypted Google OAuth 2.0 tokens for Gmail API sending per user."""

    __tablename__ = "gmail_connections"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    gmail_email = Column(String(255), nullable=False)
    encrypted_access_token = Column(Text, nullable=False)
    encrypted_refresh_token = Column(Text, nullable=True)
    token_expiry = Column(DateTime(timezone=True), nullable=True)
    scopes = Column(JSON, nullable=False, default=list)
    status = Column(
        String(30),
        nullable=False,
        default="connected",
        server_default="connected",
        index=True,
    )
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )

    user = relationship("User", foreign_keys=[user_id])


class GmailOAuthState(Base):
    """Single-use anti-CSRF / PKCE state tokens for Gmail OAuth callback."""

    __tablename__ = "gmail_oauth_states"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    state_token = Column(String(128), unique=True, index=True, nullable=False)
    code_verifier = Column(String(255), nullable=False)
    used = Column(Boolean, nullable=False, default=False, server_default="false")
    expires_at = Column(DateTime(timezone=True), nullable=False, index=True)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    user = relationship("User", foreign_keys=[user_id])


class EmailDraft(Base):
    """Stores AI-prepared or edited email drafts, explicit approval hashes, and Gmail send history."""

    __tablename__ = "email_drafts"

    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    task_id = Column(
        Integer,
        ForeignKey("tasks.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    company_name = Column(String(255), nullable=False, default="")
    recipient_email = Column(String(320), nullable=False, default="")
    cc_emails = Column(String(500), nullable=False, default="")
    bcc_emails = Column(String(500), nullable=False, default="")
    subject = Column(String(300), nullable=False, default="")
    body = Column(Text, nullable=False, default="")
    selection_reason = Column(Text, nullable=False, default="")
    source_url = Column(String(500), nullable=False, default="")
    status = Column(
        String(30),
        nullable=False,
        default="draft",
        server_default="draft",
        index=True,
    )
    approval_hash = Column(String(64), nullable=True)
    approved_at = Column(DateTime(timezone=True), nullable=True)
    gmail_message_id = Column(String(128), nullable=True)
    gmail_thread_id = Column(String(128), nullable=True)
    error_message = Column(Text, nullable=True)
    created_at = Column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at = Column(
        DateTime(timezone=True),
        server_default=func.now(),
        onupdate=func.now(),
        nullable=False,
    )
    sent_at = Column(DateTime(timezone=True), nullable=True)

    user = relationship("User", foreign_keys=[user_id])
    task = relationship("Task", back_populates="email_drafts", foreign_keys=[task_id])
