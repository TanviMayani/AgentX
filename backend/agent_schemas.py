"""Pydantic request and response schemas for AgentX task endpoints."""

from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field


class CreateTaskRequest(BaseModel):
    """Request body for submitting a new AgentX task."""

    task: str = Field(min_length=1, max_length=2000)
    conversation_id: int | None = None


class TaskStepResponse(BaseModel):
    """Serialized representation of one planned task step."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    step_number: int
    description: str
    status: str
    result: str | None = None
    created_at: datetime


class TaskResponse(BaseModel):
    """Serialized representation of an AgentX task and its plan steps."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    task_description: str
    status: str
    created_at: datetime
    updated_at: datetime
    plan: list[TaskStepResponse]


class MCPToolInfo(BaseModel):
    """Metadata describing a single tool exposed by an MCP server."""

    name: str
    description: str = ""
    input_schema: dict | None = None


class MCPToolsResponse(BaseModel):
    """Response payload listing available Playwright MCP tools."""

    server: str
    tool_count: int
    tools: list[MCPToolInfo]


class MCPBrowserTestResponse(BaseModel):
    """Response payload for the controlled https://example.com browser test."""

    success: bool
    target_url: str
    navigation_tool: str | None = None
    inspection_tool: str | None = None
    discovered_tool_count: int = 0
    page_content: str = ""
    message: str


class ExecuteTaskRequest(BaseModel):
    """Optional configuration when executing a saved AgentX task."""

    max_operations: int = Field(default=80, ge=1, le=80)
    max_pages: int = Field(default=30, ge=1, le=30)


class ReportResponse(BaseModel):
    """Metadata for a generated Excel report (never exposes server file paths)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    task_id: int
    title: str
    filename: str
    row_count: int
    column_count: int
    created_at: datetime


class ReportListItemResponse(ReportResponse):
    """Report metadata including its related task description for dashboard listing."""

    task_description: str = ""


class SystemStatusResponse(BaseModel):
    """Safe non-secret runtime status for the Settings page."""

    auth_method: str
    ai_model: str
    ollama_status: str
    ollama_model_ready: bool


class TaskApprovalResponse(BaseModel):
    """Serialized representation of a Human-in-the-Loop approval request."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    task_id: int
    user_id: int
    action_name: str
    action_description: str
    action_arguments: dict = Field(default_factory=dict)
    status: str
    requested_at: datetime
    expires_at: datetime
    decided_at: datetime | None = None
    decision_reason: str | None = None


class ApprovalDecisionRequest(BaseModel):
    """Optional decision reason provided when approving or rejecting an action."""

    reason: str | None = Field(default=None, max_length=500)


class TaskExecutionResponse(BaseModel):
    """Response payload for task execution status, answer, telemetry, and step results."""

    task_id: int
    user_id: int
    task_description: str
    status: str
    operations_used: int
    max_operations: int = 80
    max_pages: int = 30
    verified: bool
    verification_reason: str = ""
    verification_checks: dict = Field(default_factory=dict)
    final_answer: str = ""
    approval_reason: str | None = None
    current_subtask: str | None = None
    completed_subtasks: list[str] = Field(default_factory=list)
    pending_subtasks: list[str] = Field(default_factory=list)
    failed_subtasks: list[str] = Field(default_factory=list)
    current_action: str | None = None
    replan_count: int = 0
    replan_history: list[dict] = Field(default_factory=list)
    current_url: str | None = None
    pages_visited: list[str] = Field(default_factory=list)
    records_collected: int = 0
    extracted_records: list[dict] = Field(default_factory=list)
    search_results: list[dict] = Field(default_factory=list)
    generated_email_drafts: list[dict] = Field(default_factory=list)
    recovery_events: list[dict] = Field(default_factory=list)
    limit_reached_reason: str | None = None
    pending_approval: TaskApprovalResponse | None = None
    steps: list[TaskStepResponse]
    reports: list[ReportResponse] = Field(default_factory=list)
    updated_at: datetime


class ApprovalActionResponse(BaseModel):
    """Response returned after approving or rejecting a pending approval request."""

    approval: TaskApprovalResponse
    execution: TaskExecutionResponse


class ChatMessageResponse(BaseModel):
    """Serialized representation of a persisted conversation message."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    conversation_id: int
    role: str
    content: str
    created_at: datetime


class ConversationSummaryResponse(BaseModel):
    """Summary metadata for listing user-owned conversations."""

    id: int
    user_id: int
    thread_id: str
    created_at: datetime
    message_count: int = 0
    preview: str = ""


class ConversationDetailResponse(BaseModel):
    """Full conversation payload with ordered messages."""

    id: int
    user_id: int
    thread_id: str
    created_at: datetime
    messages: list[ChatMessageResponse] = Field(default_factory=list)


class SendMessageRequest(BaseModel):
    """Payload for posting a user message into a conversation."""

    content: str = Field(min_length=1, max_length=4000)


class MemoryResponse(BaseModel):
    """Serialized representation of a saved user memory."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    memory: str
    category: str
    created_at: datetime


class MemoryCreateRequest(BaseModel):
    """Request payload for creating a user memory."""

    memory: str = Field(min_length=3, max_length=500)
    category: str = Field(default="General", max_length=100)


class MemoryUpdateRequest(BaseModel):
    """Request payload for updating an existing user memory."""

    memory: str | None = Field(default=None, min_length=3, max_length=500)
    category: str | None = Field(default=None, max_length=100)


class SendMessageResponse(BaseModel):
    """Response returned after sending a message and generating a reply."""

    conversation_id: int
    thread_id: str
    user_message: ChatMessageResponse
    assistant_message: ChatMessageResponse
    memories_used: list[dict] = Field(default_factory=list)
    extracted_memories: list[MemoryResponse] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Phase 11: Document Intelligence, Gmail OAuth, & Email Approval Schemas
# ---------------------------------------------------------------------------


class DocumentSummaryResponse(BaseModel):
    """Metadata and extracted intelligence for an uploaded user document."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    original_filename: str
    file_type: str
    file_size_bytes: int
    summary: str
    extracted_text_preview: str = ""
    table_count: int = 0
    created_at: datetime


class DocumentDetailResponse(BaseModel):
    """Full extracted document details including bounded text and structured tables."""

    id: int
    user_id: int
    original_filename: str
    file_type: str
    file_size_bytes: int
    summary: str
    extracted_text: str
    structured_tables: list[dict] = Field(default_factory=list)
    created_at: datetime


class DocumentAnalyzeRequest(BaseModel):
    """Request to summarize or ask a question grounded in a user's uploaded document."""

    question: str = Field(
        default="Summarize the key points and structured facts from this document.",
        min_length=2,
        max_length=1500,
    )


class DocumentAnalyzeResponse(BaseModel):
    """Answer grounded strictly in the uploaded document content."""

    document_id: int
    original_filename: str
    question: str
    answer: str


class GmailStatusResponse(BaseModel):
    """Safe connection status for the user's Gmail integration (never exposes tokens)."""

    connected: bool
    gmail_email: str | None = None
    status: str = "disconnected"
    scopes: list[str] = Field(default_factory=list)
    account_matches_login: bool = False
    oauth_configured: bool = False
    message: str = ""


class GmailConnectResponse(BaseModel):
    """Authorization URL returned so the user can consent to Gmail access."""

    auth_url: str


class EmailDraftResponse(BaseModel):
    """Safe representation of an AI-generated or user-edited email draft/history item."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    task_id: int | None = None
    company_name: str
    recipient_email: str
    cc_emails: str = ""
    bcc_emails: str = ""
    subject: str
    body: str
    selection_reason: str = ""
    source_url: str = ""
    status: str
    is_approved: bool = False
    gmail_message_id: str | None = None
    gmail_thread_id: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime
    approved_at: datetime | None = None
    sent_at: datetime | None = None
    delivery_note: str = ""
    attachment_filename: str | None = None


class EmailDraftCreateRequest(BaseModel):
    """Payload for creating a new email draft manually."""

    task_id: int | None = None
    company_name: str = Field(default="", max_length=255)
    recipient_email: str = Field(default="", max_length=320)
    cc_emails: str = Field(default="", max_length=500)
    bcc_emails: str = Field(default="", max_length=500)
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=10000)
    selection_reason: str = Field(default="", max_length=1000)
    source_url: str = Field(default="", max_length=500)


class EmailDraftUpdateRequest(BaseModel):
    """Editable composer fields. Any update invalidates prior approval automatically."""

    company_name: str | None = Field(default=None, max_length=255)
    recipient_email: str | None = Field(default=None, max_length=320)
    cc_emails: str | None = Field(default=None, max_length=500)
    bcc_emails: str | None = Field(default=None, max_length=500)
    subject: str | None = Field(default=None, min_length=1, max_length=300)
    body: str | None = Field(default=None, min_length=1, max_length=10000)

