"""
LangGraph autonomous multi-website browser research & execution agent (Phase 8).

Preserves Phase 4 bounded execution, Phase 5 Excel reporting, and Phase 6
Human-in-the-Loop (HITL) interrupt/resume with PostgreSQL checkpoints, while
adding multi-page navigation, snapshot link extraction, duplicate URL/record
guards, dynamic structured record extraction with source URLs, and error recovery.
"""

import asyncio
import json
import logging
import re
from typing import Any, Literal, TypedDict
from uuid import uuid4

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables import RunnableConfig
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
import openpyxl
from pydantic import BaseModel, Field, ValidationError

from agents.checkpointer import (
    LangGraphCheckpoint,
    LangGraphCheckpointBlob,
    LangGraphCheckpointWrite,
    PostgresCheckpointSaver,
)
from agents.planner import (
    ensure_ollama_config,
    normalize_subtasks,
    replan_execution_plan,
    run_task_planner,
)
from database import SessionLocal
from mcp_service import (
    ALLOWED_BROWSER_TOOLS,
    APPROVAL_GATED_BROWSER_TOOLS,
    PlaywrightMCPSession,
    run_async_with_mcp_loop,
    sanitize_arguments_for_storage,
)
from services.excel_service import generate_excel_report, resolve_report_file_path
from services.gmail_service import (
    recommend_and_generate_email_drafts,
    serialize_email_draft,
)
from services.report_extractor import (
    extract_structured_report_data,
    is_excel_report_requested,
)
from services.research_helper import (
    DEFAULT_MAX_PAGES,
    MAX_ALLOWED_PAGES,
    deduplicate_records,
    extract_form_elements_from_snapshot,
    extract_links_from_snapshot,
    extract_page_records,
    extract_urls_from_text,
    is_duplicate_url,
    is_multi_page_research_task,
    next_unvisited_candidate,
    normalize_url,
    rank_records_by_salary,
    strip_playwright_boilerplate,
    summarize_browser_output,
)
from services.search_service import (
    extract_verified_emails_from_text,
    search_web_results,
    select_relevant_search_results,
)

logger = logging.getLogger("google-login-api.browser-agent")

DEFAULT_MAX_OPERATIONS = 80
MAX_ALLOWED_OPERATIONS = 80
MAX_RETRY_COUNT = 2
MAX_REPLAN_COUNT = 3

# In-memory stop flags for tasks the user stopped while they were running.
CANCELLED_TASK_IDS: set[int] = set()


def request_task_cancel(task_id: int | None) -> None:
    """Mark a running task as stopped so the graph exits at the next decision."""
    if task_id is not None:
        CANCELLED_TASK_IDS.add(int(task_id))


def clear_task_cancel(task_id: int | None) -> None:
    """Forget a stop flag when a task starts or finishes."""
    if task_id is not None:
        CANCELLED_TASK_IDS.discard(int(task_id))


def is_task_cancelled(task_id: int | None) -> bool:
    """Return True when the user asked to stop this task."""
    return task_id is not None and int(task_id) in CANCELLED_TASK_IDS

NUMBER_WORDS: dict[str, int] = {
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "twelve": 12,
    "fifteen": 15,
    "twenty": 20,
}

BLOCKED_PAGE_RE = re.compile(
    r"\b(403\s+forbidden|access\s+denied|just\s+a\s+moment|attention\s+required!\s*\|\s*cloudflare|verify\s+you\s+are\s+human|request\s+blocked|error\s+1020)\b",
    re.IGNORECASE,
)

# Explicit sensitive intent patterns that require human approval.
SENSITIVE_ACTION_PATTERNS: tuple[tuple[str, str, str], ...] = (
    ("submit_form", r"\b(submit|fill\s+out|fill\s+in)\b.*\b(form|application|checkout)\b", "submitting a form or application"),
    ("publish_content", r"\b(publish|post)\b.*\b(article|blog|comment|content|tweet)\b", "publishing external content"),
    ("make_purchase", r"\b(buy|purchase|order|checkout|pay|payment|transfer\s+money)\b", "making a purchase or payment"),
    ("delete_data", r"\b(delete|remove|drop|erase|destroy|modify\s+user)\b", "deleting or modifying important data"),
    ("file_transfer", r"\b(download|install|upload)\b.*\b(file|exe|script|zip|pdf|attachment)\b", "downloading or uploading files"),
    ("shell_command", r"\b(shell|terminal|powershell|bash|cmd|command\s+prompt|run\s+command|execute\s+command)\b", "executing shell commands"),
    ("local_file_access", r"(file://|[a-zA-Z]:\\\\|local\s+file|read\s+c:)", "accessing local files"),
)

# Phrases that explicitly require an interactive DOM click/hover/select/type (not passive link following).
INTERACTIVE_TASK_RE = re.compile(
    r"\b(click|press|tap|hover|select|dropdown|type\s+into|fill\s+field|scroll|go\s+back|back\s+button|submit|form|button)\b",
    re.IGNORECASE,
)
EMAIL_TASK_RE = re.compile(
    r"\b(mail\s+to|email\s+to|send\s+(?:an?\s+|[^.\n]{0,30}\s+)?(?:e-?mail|mail)|send\s+(?:it|this|that|the\s+(?:report|excel|file|results?|details?|summary|list))?\s+to|forward\s+(?:it|this|that|the\s+report)?\s*to|share\s+(?:it|this|that|the\s+report)?\s*(?:to|with)|deliver\s+(?:it|this|that|the\s+report)?\s*to|write\s+(?:an?\s+|[^.\n]{0,30}\s+)?(?:e-?mail|mail)|compose\s+(?:an?\s+|[^.\n]{0,30}\s+)?(?:e-?mail|mail)|apply\s+to|apply\s+by\s+email|prepare\s+(?:application\s+|job\s+)?emails?|draft\s+(?:an?\s+)?emails?|email\s+(?:drafts?|companies|recruiters)|contact\s+companies)\b",
    re.IGNORECASE,
)
EMAIL_DELIVERY_HINT_RE = re.compile(
    r"\b(send|mail|email|e-mail|forward|share|deliver|reply|write|apply|contact|to)\b",
    re.IGNORECASE,
)
WEB_OR_EXCEL_NEEDED_RE = re.compile(
    r"\b(find|search|research|open|visit|browse|website|site|webpage|page|url|link|scrape|check|look\s+up|compare|list|internships?|jobs?|companies|excel|xlsx|spreadsheet|report)\b",
    re.IGNORECASE,
)


LOGIN_PATTERN = re.compile(
    r"\b(password|login|sign\s*in|signin|authenticate|credential|username|user\s*name)\b",
    re.IGNORECASE,
)


def is_email_workflow_requested(task_text: str) -> bool:
    """Return True when the task explicitly asks to prepare, compose, or send emails.

    Tasks that are clearly login/authentication flows (contain password, login,
    sign in, credentials, etc.) are NOT treated as email workflows even if they
    mention an email address — that address is likely a username, not a recipient.
    """
    text = task_text or ""
    if LOGIN_PATTERN.search(text):
        return False
    if EMAIL_TASK_RE.search(text):
        return True
    # Any task containing a valid recipient email address plus a send/forward/to verb expects email drafting.
    if extract_verified_emails_from_text(text) and EMAIL_DELIVERY_HINT_RE.search(text):
        return True
    return False


def is_direct_compose_only_email_task(task_text: str) -> bool:
    """Return True for pure compose/send email tasks that do not require web browsing."""
    text = task_text or ""
    if not is_email_workflow_requested(text):
        return False
    if extract_urls_from_text(text):
        return False
    if WEB_OR_EXCEL_NEEDED_RE.search(text) or INTERACTIVE_TASK_RE.search(text):
        return False
    return True


class DecisionOutputSchema(BaseModel):
    """Structured decision expected from Qwen 2.5 7B in the Decision Node."""

    decision: Literal["call_tool", "finish", "approval_required"]
    tool_name: str | None = None
    arguments: dict[str, Any] | None = Field(default_factory=dict)
    reason: str = Field(default="Proceeding with task execution.")


class VerificationOutputSchema(BaseModel):
    """Structured verification and final response from Qwen 2.5 7B."""

    verified: bool
    verification_reason: str = Field(min_length=1)
    final_answer: str = Field(min_length=1)


class ExecutionState(TypedDict):
    """State passed across all nodes of the LangGraph browser execution workflow."""

    task: str
    required_output: str
    user_id: int | None
    task_id: int | None
    user_memories: list[dict[str, Any]]
    conversation_context: list[dict[str, str]]
    plan_steps: list[dict[str, Any]]
    subtasks: list[dict[str, Any]]
    current_subtask: str | None
    completed_subtasks: list[str]
    pending_subtasks: list[str]
    failed_subtasks: list[str]
    current_action: str | None
    allowed_tools: list[dict[str, Any]]
    approval_gated_tools: list[dict[str, Any]]
    current_url: str | None
    needs_snapshot: bool
    needs_replan: bool
    replan_count: int
    replan_history: list[dict[str, Any]]
    last_failure_reason: str | None
    pages_visited: list[str]
    failed_urls: list[str]
    candidate_urls: list[str]
    discovered_links: list[dict[str, str]]
    form_elements: list[dict[str, str]]
    extracted_records: list[dict[str, Any]]
    recovery_events: list[dict[str, Any]]
    limit_reached_reason: str | None
    max_pages: int
    operation_count: int
    max_operations: int
    retry_count: int
    pending_action: dict[str, Any] | None
    pending_approval: dict[str, Any] | None
    last_observation: dict[str, Any] | None
    observations: list[dict[str, Any]]
    executed_steps: list[dict[str, Any]]
    next_decision: str
    verified: bool
    verification_reason: str
    verification_checks: dict[str, Any]
    final_status: str
    final_answer: str
    approval_reason: str | None
    report_requested: bool
    generated_report: dict[str, Any] | None
    report_message: str | None
    search_results: list[dict[str, Any]]
    email_requested: bool
    generated_email_drafts: list[dict[str, Any]]


def _sync_subtask_tracking(subtasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute completed, pending, failed, and active subtask summaries."""
    completed: list[str] = []
    pending: list[str] = []
    failed: list[str] = []
    current_subtask: str | None = None

    for st in subtasks:
        desc = st.get("description", "")
        status = st.get("status", "pending")
        if status == "completed":
            completed.append(desc)
        elif status == "failed":
            failed.append(desc)
        else:
            pending.append(desc)
            if current_subtask is None:
                current_subtask = desc

    return {
        "subtasks": subtasks,
        "completed_subtasks": completed,
        "pending_subtasks": pending,
        "failed_subtasks": failed,
        "current_subtask": current_subtask,
    }


def _update_next_subtask_status(
    subtasks: list[dict[str, Any]],
    *,
    kind: Literal["browser", "excel", "approval", "any"],
    new_status: str,
    result_note: str = "",
) -> list[dict[str, Any]]:
    """Update the next pending/in-progress subtask matching `kind` cleanly."""
    updated = [dict(st) for st in subtasks]
    target_idx: int | None = None
    for idx, st in enumerate(updated):
        if st.get("status") not in ("pending", "in_progress", "approval_required"):
            continue
        if kind == "browser" and st.get("requires_browser"):
            target_idx = idx
            break
        if kind == "excel" and st.get("requires_excel"):
            target_idx = idx
            break
        if kind == "approval" and st.get("requires_approval"):
            target_idx = idx
            break
        if kind == "any":
            target_idx = idx
            break

    if target_idx is None and kind != "any":
        for idx, st in enumerate(updated):
            if st.get("status") in ("pending", "in_progress"):
                if kind == "excel" and "excel" in st.get("description", "").lower():
                    target_idx = idx
                    break
                if kind == "browser" and not st.get("requires_excel"):
                    target_idx = idx
                    break

    if target_idx is not None:
        updated[target_idx]["status"] = new_status
        if result_note:
            updated[target_idx]["result"] = result_note[:300]
    return updated


def _mark_recovered_browser_subtasks(subtasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark failed source subtasks as recovered after an alternate source succeeds."""
    updated: list[dict[str, Any]] = []
    for st in subtasks:
        note = str(st.get("result") or "").lower()
        is_replaced_source = (
            st.get("status") == "failed"
            and st.get("requires_browser")
            and ("next source" in note or "next queued" in note or "alternate" in note)
        )
        if is_replaced_source:
            recovered = dict(st)
            recovered["status"] = "completed"
            recovered["result"] = "Recovered: data collected from an alternate working source."
            updated.append(recovered)
        else:
            updated.append(dict(st))
    return updated


def _is_empty_snapshot(content: str) -> bool:
    """Return True when a Playwright MCP snapshot has no meaningful page content."""
    text = (content or "").strip()
    if not text:
        return True
    yaml_match = re.search(r"```yaml\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if yaml_match:
        body = yaml_match.group(1).strip()
        if not body or body in {"- generic:", "[]", "{}"}:
            return True
    return False


def _is_access_blocked_snapshot(content: str) -> bool:
    """Return True when a webpage snapshot indicates HTTP 403 / Cloudflare / bot block."""
    text = (content or "").strip()
    if not text:
        return False
    return bool(BLOCKED_PAGE_RE.search(text[:2500]))


def _detect_requested_count(task_text: str) -> int | None:
    """Detect an explicit small item count requested in the task (e.g., '5 AI internships', 'top3 news')."""
    item_nouns = (
        r"(?:interns?\w*|jobs?|news|headlines?|stories|updates?|articles?|reports?|"
        r"results?|items?|companies|sites?|websites?|records?|topics?|opportunities|roles?|openings?)"
    )
    digit_match = re.search(
        rf"\b(?:top\s*)?(\d{{1,2}})\s+(?:[a-z0-9/]+\s+){{0,4}}{item_nouns}\b",
        task_text or "",
        flags=re.IGNORECASE,
    )
    if digit_match:
        val = int(digit_match.group(1))
        return val if val > 0 else None

    word_match = re.search(
        r"\b(" + "|".join(NUMBER_WORDS.keys()) + rf")\s+(?:[a-z0-9/]+\s+){{0,4}}{item_nouns}\b",
        task_text or "",
        flags=re.IGNORECASE,
    )
    if word_match:
        return NUMBER_WORDS.get(word_match.group(1).lower())
    return None


def compute_adaptive_budgets(
    task_text: str,
    requested_ops: int,
    requested_pages: int,
) -> tuple[int, int]:
    """Scale default budgets cleanly for min-to-max tasks while respecting hard ceilings."""
    bounded_ops = min(max(1, requested_ops), MAX_ALLOWED_OPERATIONS)
    bounded_pages = min(max(1, requested_pages), MAX_ALLOWED_PAGES)

    target_count = _detect_requested_count(task_text)
    if target_count and requested_pages >= DEFAULT_MAX_PAGES:
        scaled_pages = min(MAX_ALLOWED_PAGES, max(bounded_pages, target_count + 3))
        scaled_ops = min(MAX_ALLOWED_OPERATIONS, max(bounded_ops, scaled_pages * 2 + 6))
        return scaled_ops, scaled_pages

    return bounded_ops, bounded_pages


def _audit_verification_checks(state: ExecutionState) -> dict[str, Any]:
    """Programmatically verify gathered evidence, source URLs, and duplicate guards."""
    successful_obs = [o for o in state.get("observations", []) if o.get("success")]
    raw_records = list(state.get("extracted_records") or [])
    deduped_records = deduplicate_records(raw_records)
    subtasks = list(state.get("subtasks") or [])

    failed_browser_subtasks = [
        st for st in subtasks if st.get("status") == "failed" and st.get("requires_browser")
    ]
    all_have_source = (
        all(bool(str(rec.get("source_url") or "").strip()) for rec in deduped_records)
        if deduped_records
        else True
    )
    useful_records = bool(deduped_records) or any(
        len((o.get("content") or "").strip()) > 30 for o in successful_obs
    )
    no_dups = len(deduped_records) == len(raw_records)
    requested_count = _detect_requested_count(state.get("task", ""))
    count_shortfall = (
        requested_count is not None and len(deduped_records) < requested_count
    )
    # A blocked/failed source is only a blocker when no other source recovered the data.
    recovered_browser_failures = bool(failed_browser_subtasks) and bool(successful_obs)
    required_subtasks_completed = bool(successful_obs) and (
        len(failed_browser_subtasks) == 0 or not count_shortfall
    )

    return {
        "has_successful_observation": bool(successful_obs),
        "required_subtasks_completed": required_subtasks_completed,
        "useful_records_collected": useful_records,
        "no_duplicate_records": no_dups,
        "missing_values_handled_honestly": True,
        "all_records_have_source_url": all_have_source,
        "excel_requested": bool(state.get("report_requested")),
        "excel_reopened_and_readable": None if state.get("report_requested") else True,
        "requested_record_count": requested_count,
        "collected_record_count": len(deduped_records),
        "count_shortfall": count_shortfall,
        "recovered_browser_failures": recovered_browser_failures,
        "output_matches_request": bool(successful_obs) and not count_shortfall and required_subtasks_completed,
    }


def detect_sensitive_intent(task_text: str) -> tuple[str, str] | None:
    """Return (action_name, reason) if a task requests a restricted external action."""
    lowered = task_text.lower()
    for action_name, pattern, reason in SENSITIVE_ACTION_PATTERNS:
        if re.search(pattern, lowered):
            return (
                action_name,
                f"Task requires {reason}, which requires explicit human approval.",
            )
    return None


def get_task_thread_id(task_id: int | None) -> str:
    """Return deterministic LangGraph checkpoint thread_id for a database task."""
    if task_id is not None:
        return f"agentx_task_{task_id}"
    return f"agentx_adhoc_{uuid4().hex[:8]}"


def clear_thread_checkpoints(thread_id: str) -> None:
    """Clear previous LangGraph checkpoints for a thread before a fresh run."""
    db = SessionLocal()
    try:
        db.query(LangGraphCheckpointWrite).filter(
            LangGraphCheckpointWrite.thread_id == thread_id
        ).delete()
        db.query(LangGraphCheckpointBlob).filter(
            LangGraphCheckpointBlob.thread_id == thread_id
        ).delete()
        db.query(LangGraphCheckpoint).filter(
            LangGraphCheckpoint.thread_id == thread_id
        ).delete()
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def _strip_code_fences(text: str) -> str:
    """Strip optional Markdown code fences from LLM JSON responses."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _extract_json_object(text: str) -> str:
    """Return the JSON object part of an LLM response, even with extra text around it."""
    cleaned = _strip_code_fences(text)
    try:
        json.loads(cleaned)
        return cleaned
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            return cleaned[start : end + 1]
        return cleaned


def _create_llm() -> ChatOllama:
    """Create a local Ollama Qwen 2.5 7B chat client from .env settings."""
    base_url, model_name = ensure_ollama_config()
    return ChatOllama(
        model=model_name,
        base_url=base_url,
        temperature=0.1,
        format="json",
    )


def planner_node(state: ExecutionState) -> dict[str, Any]:
    """
    Planner Node:
    1. Checks if the task immediately requests a sensitive external action.
    2. Extracts seed URLs from the task into `candidate_urls`.
    3. Reuses an existing Phase 2 decomposed plan or runs Qwen 2.5 7B decomposition.
    """
    task_text = state["task"]
    logger.info("Planner started for task execution.")

    sensitive = detect_sensitive_intent(task_text)
    if sensitive:
        action_name, reason = sensitive
        logger.warning("Sensitive action detected in planner (%s): %s", action_name, reason)
        return {
            "next_decision": "approval_required",
            "current_action": f"Waiting for human approval ({action_name})",
            "approval_reason": reason,
            "pending_approval": {
                "action_name": action_name,
                "action_description": reason,
                "action_arguments": sanitize_arguments_for_storage(
                    {"requested_task": task_text[:500]}
                ),
            },
        }

    seed_urls = extract_urls_from_text(task_text)
    existing_candidates = list(state.get("candidate_urls") or [])
    for url in seed_urls:
        if url not in existing_candidates:
            existing_candidates.append(url)

    existing_steps = state.get("plan_steps") or []
    if existing_steps:
        subtasks = normalize_subtasks(existing_steps)
        tracking = _sync_subtask_tracking(subtasks)
        logger.info(
            "Reusing decomposed execution plan (%d subtasks, %d seed URLs).",
            len(subtasks),
            len(existing_candidates),
        )
        return {
            "plan_steps": existing_steps,
            **tracking,
            "current_action": "Evaluating initial plan",
            "candidate_urls": existing_candidates,
            "next_decision": "continue",
        }

    plan_output = run_task_planner(
        task_text,
        user_memories=state.get("user_memories"),
        conversation_context=state.get("conversation_context"),
    )
    generated_steps = plan_output.get("plan_steps", [])
    subtasks = normalize_subtasks(
        plan_output.get("subtasks") or generated_steps
    )
    tracking = _sync_subtask_tracking(subtasks)
    logger.info(
        "Generated decomposed execution plan (%d subtasks, %d seed URLs).",
        len(subtasks),
        len(existing_candidates),
    )
    return {
        "required_output": plan_output.get("required_output") or state.get("required_output", ""),
        "plan_steps": generated_steps,
        **tracking,
        "current_action": "Evaluating initial plan",
        "candidate_urls": existing_candidates,
        "next_decision": "continue",
    }


def search_node(state: ExecutionState) -> dict[str, Any]:
    """
    Search Node (Phase 11):
    Runs dynamic web search via DuckDuckGo ONLY when the task needs web discovery
    and has no explicit seed URLs yet. Lets Qwen select strictly from verified URLs.
    """
    existing_candidates = list(state.get("candidate_urls") or [])
    if existing_candidates or state.get("search_results"):
        return {}

    task_text = state["task"]
    if is_direct_compose_only_email_task(task_text) or not (
        is_multi_page_research_task(task_text) or is_email_workflow_requested(task_text)
    ):
        return {}

    executed_steps = list(state.get("executed_steps") or [])
    recovery_events = list(state.get("recovery_events") or [])
    search_res = search_web_results(task_text, max_results=20)
    verified_hits = search_res.get("results") or []

    if not search_res.get("success") or not verified_hits:
        err_msg = search_res.get("error") or "Web search returned no verified URLs."
        recovery_events.append(
            {
                "step_number": len(executed_steps) + 1,
                "url": "web_search",
                "error": err_msg,
                "recovery": "Web search returned no results; avoiding fabricated URLs.",
            }
        )
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": "Search internet for relevant websites",
                "status": "failed",
                "result": err_msg,
            }
        )
        return {
            "search_results": [],
            "executed_steps": executed_steps,
            "recovery_events": recovery_events,
            "last_failure_reason": err_msg,
            "current_action": "Web search returned no verified results",
        }

    selected_urls = select_relevant_search_results(
        task_description=task_text,
        search_results=verified_hits,
        max_urls=min(len(verified_hits), state.get("max_pages", DEFAULT_MAX_PAGES) + 4),
    )
    for url in selected_urls:
        if not is_duplicate_url(url, existing_candidates):
            existing_candidates.append(url)
    for hit in verified_hits:
        u = hit.get("url", "")
        if u and not is_duplicate_url(u, existing_candidates):
            existing_candidates.append(u)

    executed_steps.append(
        {
            "step_number": len(executed_steps) + 1,
            "description": f"Search web ({len(verified_hits)} verified results)",
            "status": "completed",
            "result": f"Selected {len(selected_urls)} verified URL(s): {', '.join(selected_urls)}",
        }
    )
    return {
        "search_results": verified_hits,
        "candidate_urls": existing_candidates,
        "executed_steps": executed_steps,
        "current_action": f"Selected {len(selected_urls)} website(s) from web search",
    }


def decision_node(state: ExecutionState) -> dict[str, Any]:
    """
    Decision Node:
    Considers current objective, completed vs pending/failed subtasks, missing info,
    previous action result, and adaptive replanning within strict MCP allowlists & HITL rules.
    """
    pages_visited = list(state.get("pages_visited") or [])
    failed_urls = list(state.get("failed_urls") or [])
    candidate_urls = list(state.get("candidate_urls") or [])
    needs_snapshot = bool(state.get("needs_snapshot"))
    max_pages = state.get("max_pages", DEFAULT_MAX_PAGES)
    subtasks = [dict(st) for st in (state.get("subtasks") or [])]
    replan_count = int(state.get("replan_count") or 0)
    replan_history = list(state.get("replan_history") or [])
    recovery_events = list(state.get("recovery_events") or [])
    plan_steps = list(state.get("plan_steps") or [])

    if is_task_cancelled(state.get("task_id")):
        logger.info(
            "Task id=%s stopped by user; halting execution.", state.get("task_id")
        )
        return {
            "next_decision": "cancelled",
            "final_status": "failed",
            "verified": False,
            "final_answer": "Task stopped by user.",
            "current_action": "Stopped by user",
            "pending_action": None,
            "pending_approval": None,
        }

    if state["operation_count"] >= state["max_operations"]:
        limit_msg = (
            f"Reached maximum browser operation limit ({state['max_operations']})."
        )
        logger.info("%s Moving to verification.", limit_msg)
        return {
            "next_decision": "finish",
            "current_action": "Verifying gathered results (operation limit reached)",
            "limit_reached_reason": state.get("limit_reached_reason") or limit_msg,
            "pending_action": None,
        }

    # Bounded adaptive replanning if triggered by a failure & no direct candidate was queued.
    if (
        state.get("needs_replan")
        and replan_count < MAX_REPLAN_COUNT
        and state["operation_count"] < state["max_operations"]
    ):
        completed_list = [s for s in subtasks if s.get("status") == "completed"]
        failed_list = [s for s in subtasks if s.get("status") == "failed"]
        failure_reason = (
            state.get("last_failure_reason")
            or "Previous navigation or snapshot failed."
        )
        replan = replan_execution_plan(
            task_description=state["task"],
            completed_subtasks=completed_list,
            failed_subtasks=failed_list,
            visited_urls=pages_visited,
            failure_reason=failure_reason,
            candidate_urls=candidate_urls,
        )
        added_urls: list[str] = []
        for alt in replan.get("alternative_urls", []):
            norm_alt = normalize_url(alt)
            if (
                norm_alt
                and not is_duplicate_url(norm_alt, pages_visited)
                and not is_duplicate_url(norm_alt, failed_urls)
                and not is_duplicate_url(norm_alt, candidate_urls)
            ):
                candidate_urls.append(norm_alt)
                added_urls.append(norm_alt)

        preserved = [
            s for s in subtasks if s.get("status") in ("completed", "failed")
        ]
        revised_pending = normalize_subtasks(replan.get("revised_steps") or [])
        merged_raw = preserved + revised_pending
        subtasks = normalize_subtasks(merged_raw)
        plan_steps = [
            {
                "step_number": st["step_number"],
                "description": st["description"],
                "depends_on": st.get("depends_on", []),
                "requires_browser": st.get("requires_browser", False),
                "requires_excel": st.get("requires_excel", False),
                "requires_approval": st.get("requires_approval", False),
            }
            for st in subtasks
        ]
        replan_count += 1
        replan_note = replan.get("reason") or "Revised remaining subtasks."
        replan_history.append(
            {
                "attempt": replan_count,
                "reason": replan_note,
                "added_urls": added_urls,
            }
        )
        recovery_events.append(
            {
                "step_number": len(state.get("executed_steps") or []),
                "url": state.get("current_url") or "replan",
                "error": failure_reason,
                "recovery": f"Replan #{replan_count}: {replan_note}",
            }
        )
        logger.info(
            "Adaptive replan #%d completed (%d alternative URLs, %d subtasks).",
            replan_count,
            len(added_urls),
            len(subtasks),
        )

    tracking = _sync_subtask_tracking(subtasks)

    if is_direct_compose_only_email_task(state["task"]) and not candidate_urls:
        logger.info("Direct email compose task requires no browser navigation; moving to draft generation.")
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "next_decision": "finish",
            "current_action": "Preparing email draft",
            "pending_action": None,
        }

    # Always capture a snapshot for the freshly navigated page before moving on.
    if needs_snapshot and state.get("current_url"):
        logger.info(
            "Capturing snapshot for newly navigated page '%s'.",
            state["current_url"],
        )
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "current_action": f"Capturing snapshot of {state['current_url']}",
            "next_decision": "call_tool",
            "pending_action": {
                "tool_name": "browser_snapshot",
                "arguments": {},
                "reason": f"Capture page snapshot of {state['current_url']}.",
                "is_approved": False,
            },
        }

    next_candidate = next_unvisited_candidate(candidate_urls, pages_visited + failed_urls)
    if len(pages_visited) >= max_pages and not INTERACTIVE_TASK_RE.search(state["task"]):
        limit_msg = (
            f"Reached maximum research page limit ({max_pages} pages)."
            if next_candidate
            else None
        )
        if limit_msg:
            logger.info("%s Moving to verification.", limit_msg)
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "next_decision": "finish",
            "current_action": "Verifying collected research",
            "limit_reached_reason": state.get("limit_reached_reason") or limit_msg,
            "pending_action": None,
        }

    allowed_tools = state.get("allowed_tools") or []
    approval_gated_tools = state.get("approval_gated_tools") or []
    if not allowed_tools:
        logger.error("No allowlisted MCP browser tools were discovered.")
        return {
            **tracking,
            "next_decision": "failed",
            "current_action": "Failed: no MCP tools available",
            "final_status": "failed",
            "verification_reason": "No allowlisted browser tools are available from MCP.",
            "pending_action": None,
        }

    has_snapshot = any(
        obs.get("success")
        and (
            obs.get("tool_name") == "browser_snapshot"
            or _has_inline_snapshot(obs.get("content", ""))
        )
        for obs in state.get("observations", [])
    )
    task_requests_interaction = bool(INTERACTIVE_TASK_RE.search(state["task"]))
    requested_target_count = _detect_requested_count(state["task"])
    current_unique_records = len(deduplicate_records(state.get("extracted_records") or []))

    # Early completion: stop browsing immediately once the requested item count is satisfied.
    if (
        has_snapshot
        and not task_requests_interaction
        and requested_target_count is not None
        and current_unique_records >= requested_target_count
    ):
        logger.info(
            "Target count (%d/%d records) satisfied; finishing research early.",
            current_unique_records,
            requested_target_count,
        )
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "current_action": "Target records collected; verifying results",
            "next_decision": "finish",
            "pending_action": None,
        }

    # Fast-finish for simple single-page read-only tasks once the snapshot is captured
    # and no unvisited candidate URLs or interactive steps remain.
    if (
        has_snapshot
        and not next_candidate
        and not task_requests_interaction
        and not is_multi_page_research_task(state["task"])
    ):
        logger.info("Single-page snapshot captured; moving directly to verification.")
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "current_action": "Verifying captured page content",
            "next_decision": "finish",
            "pending_action": None,
        }

    if not task_requests_interaction and detect_sensitive_intent(state["task"]) is None:
        if next_candidate and len(pages_visited) < max_pages:
            logger.info("Routing directly to next research URL '%s' without extra LLM hop.", next_candidate)
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": f"Navigating to {next_candidate}",
                "next_decision": "call_tool",
                "pending_action": {
                    "tool_name": "browser_navigate",
                    "arguments": {"url": next_candidate},
                    "reason": f"Visit queued research URL {next_candidate}.",
                    "is_approved": False,
                },
            }
        if has_snapshot and not next_candidate:
            logger.info("All queued research URLs inspected; moving directly to verification.")
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": "Verifying collected research",
                "next_decision": "finish",
                "pending_action": None,
            }

    approval_tools_summary = (
        [
            {
                "name": tool["name"],
                "description": tool.get("description", ""),
                "input_schema": tool.get("input_schema", {}),
            }
            for tool in approval_gated_tools
        ]
        if (task_requests_interaction and has_snapshot)
        else []
    )

    llm = _create_llm()

    read_only_summary = [
        {
            "name": tool["name"],
            "description": tool.get("description", ""),
            "input_schema": tool.get("input_schema", {}),
        }
        for tool in allowed_tools
    ]
    observations_summary = [
        {
            "tool_name": obs["tool_name"],
            "source_url": obs.get("source_url") or (obs.get("arguments") or {}).get("url") or "",
            "success": obs["success"],
            "error_type": obs.get("error_type"),
            "content_preview": obs["content"][:1500],
        }
        for obs in state.get("observations", [])[-4:]
    ]

    system_prompt = (
        "You are AgentX, a safe autonomous multi-website research operator.\n"
        "Decide the single next action from: (1) the task objective and active subtask, (2) completed vs pending/failed subtasks, "
        "(3) what information is still missing, and (4) the previous action outcome shown in recent_observations.\n"
        "Tools:\n"
        "1. Safe read/navigation tools (allowed_tools: browser_navigate, browser_snapshot, browser_navigate_back, browser_press_key [scroll keys], browser_wait_for, browser_find) — run without approval.\n"
        "2. Interactive tools (approval_gated_tools: browser_click, browser_hover, browser_select_option, browser_type) — ALWAYS require human approval (decision='approval_required').\n\n"
        "Decision Rules (STRICT):\n"
        "- NEVER execute form submissions, logins, passwords, purchases, or emails WITHOUT explicit human approval.\n"
        "- If the user's task explicitly asks to log in, fill a form, select an option, or type credentials, propose the corresponding approval_gated_tool (browser_type / browser_select_option / browser_click) with decision='approval_required' — the human will approve or reject.\n"
        "- NEVER navigate to a URL already listed in pages_visited or failed_urls.\n"
        "- If unvisited_candidate_urls is non-empty and pages_visited < max_pages, call 'browser_navigate' with the next unvisited URL.\n"
        "- If all useful research pages were visited & snapshotted (or previous URL failed with no safe alternative), return decision='finish'.\n"
        "- Excel report generation runs automatically after decision='finish'; NEVER return approval_required just for Excel.\n"
        "- Always set 'arguments' to a JSON object (never null).\n"
        "- ELEMENT REFERENCES: When calling 'browser_type' or 'browser_select_option', use the exact 'ref' value from `form_elements` (e.g. \"e27\") as the element target. NEVER use descriptive names like \"username\" or \"role\" — they will not match. The `form_elements` list contains {ref, type, description} for every input/select/button found on the current page.\n"
        "- For 'browser_type', arguments should be {\"target\": \"<ref_id>\", \"text\": \"<value>\"}.\n"
        "- For 'browser_select_option', arguments should be {\"target\": \"<ref_id>\", \"option\": \"<visible text>\"}.\n\n"
        "Respond ONLY with valid JSON matching:\n"
        "{\n"
        '  "decision": "call_tool" | "finish" | "approval_required",\n'
        '  "tool_name": "tool_name" | null,\n'
        '  "arguments": {},\n'
        '  "reason": "brief reason"\n'
        "}"
    )

    form_elements = state.get("form_elements") or []
    form_summary = [
        {
            "ref": fe.get("ref", ""),
            "type": fe.get("type", ""),
            "description": (fe.get("description") or "")[:200],
        }
        for fe in form_elements[:30]
    ]

    user_prompt = json.dumps(
        {
            "task": state["task"],
            "required_output": state.get("required_output", ""),
            "current_subtask": tracking["current_subtask"],
            "completed_subtasks": tracking["completed_subtasks"],
            "pending_subtasks": tracking["pending_subtasks"],
            "failed_subtasks": tracking["failed_subtasks"],
            "allowed_tools": read_only_summary,
            "approval_gated_tools": approval_tools_summary,
            "pages_visited": pages_visited,
            "failed_urls": failed_urls,
            "unvisited_candidate_urls": [
                u for u in candidate_urls if not is_duplicate_url(u, pages_visited + failed_urls)
            ],
            "max_pages": max_pages,
            "operations_used": state["operation_count"],
            "max_operations": state["max_operations"],
            "extracted_records_count": len(state.get("extracted_records") or []),
            "recent_observations": observations_summary,
            "form_elements": form_summary,
        },
        ensure_ascii=False,
    )

    response = llm.invoke(
        [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]
    )
    raw_text = (
        response.content
        if isinstance(response.content, str)
        else str(response.content)
    )

    try:
        raw_obj = json.loads(_strip_code_fences(raw_text))
        if isinstance(raw_obj, dict):
            if raw_obj.get("decision") in (
                ALLOWED_BROWSER_TOOLS + APPROVAL_GATED_BROWSER_TOOLS
            ):
                raw_obj["tool_name"] = raw_obj["decision"]
                raw_obj["decision"] = (
                    "call_tool"
                    if raw_obj["tool_name"] in ALLOWED_BROWSER_TOOLS
                    else "approval_required"
                )
            if raw_obj.get("arguments") is None:
                raw_obj["arguments"] = {}
        parsed = DecisionOutputSchema.model_validate(raw_obj)
    except (json.JSONDecodeError, ValidationError) as exc:
        logger.warning(
            "Decision parsing failed (%s); checking candidate queue.",
            type(exc).__name__,
        )
        if next_candidate and len(pages_visited) < max_pages:
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": f"Navigating to {next_candidate}",
                "next_decision": "call_tool",
                "pending_action": {
                    "tool_name": "browser_navigate",
                    "arguments": {"url": next_candidate},
                    "reason": f"Visit queued research URL {next_candidate}.",
                    "is_approved": False,
                },
            }
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "current_action": "Verifying results",
            "next_decision": "finish",
            "pending_action": None,
        }

    parsed_args = sanitize_arguments_for_storage(parsed.arguments or {})
    logger.info(
        "Next action decision: %s (tool=%s, reason=%s).",
        parsed.decision,
        parsed.tool_name,
        parsed.reason,
    )

    # Intercept any sensitive or non-read-only tool into HITL approval.
    if parsed.decision == "approval_required" or (
        parsed.tool_name and parsed.tool_name not in ALLOWED_BROWSER_TOOLS
    ):
        if (
            has_snapshot
            and not task_requests_interaction
            and detect_sensitive_intent(state["task"]) is None
        ):
            if next_candidate and len(pages_visited) < max_pages:
                return {
                    **tracking,
                    "plan_steps": plan_steps,
                    "candidate_urls": candidate_urls,
                    "needs_replan": False,
                    "replan_count": replan_count,
                    "replan_history": replan_history,
                    "recovery_events": recovery_events,
                    "current_action": f"Navigating to {next_candidate}",
                    "next_decision": "call_tool",
                    "pending_action": {
                        "tool_name": "browser_navigate",
                        "arguments": {"url": next_candidate},
                        "reason": f"Visit next unvisited URL {next_candidate}.",
                        "is_approved": False,
                    },
                }
            logger.info(
                "Read-only/Excel research task already has snapshots; routing to verification."
            )
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": "Verifying collected research",
                "next_decision": "finish",
                "pending_action": None,
            }

        action_name = parsed.tool_name or "sensitive_action"
        if (
            action_name in APPROVAL_GATED_BROWSER_TOOLS
            and state.get("current_url")
            and not has_snapshot
        ):
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": "Capturing snapshot to inspect target element",
                "next_decision": "call_tool",
                "pending_action": {
                    "tool_name": "browser_snapshot",
                    "arguments": {},
                    "reason": "Capture page snapshot to locate target element reference.",
                    "is_approved": False,
                },
            }
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "current_action": f"Awaiting human approval ({action_name})",
            "next_decision": "approval_required",
            "approval_reason": parsed.reason,
            "pending_action": None,
            "pending_approval": {
                "action_name": action_name,
                "action_description": parsed.reason,
                "action_arguments": parsed_args,
            },
        }

    if parsed.decision == "finish":
        if (
            next_candidate
            and len(pages_visited) < max_pages
            and state["operation_count"] + 2 <= state["max_operations"]
            and is_multi_page_research_task(state["task"])
        ):
            logger.info(
                "Queued research URL '%s' still unvisited; navigating before finishing.",
                next_candidate,
            )
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": f"Navigating to {next_candidate}",
                "next_decision": "call_tool",
                "pending_action": {
                    "tool_name": "browser_navigate",
                    "arguments": {"url": next_candidate},
                    "reason": f"Visit remaining research URL {next_candidate}.",
                    "is_approved": False,
                },
            }
        return {
            **tracking,
            "plan_steps": plan_steps,
            "candidate_urls": candidate_urls,
            "needs_replan": False,
            "replan_count": replan_count,
            "replan_history": replan_history,
            "recovery_events": recovery_events,
            "current_action": "Verifying collected findings",
            "next_decision": "finish",
            "pending_action": None,
        }

    # Guard against duplicate URL revisits, already-failed URLs, or exceeding max_pages.
    if parsed.tool_name == "browser_navigate":
        requested_url = str(parsed_args.get("url", "")).strip()
        if is_duplicate_url(requested_url, pages_visited + failed_urls):
            if next_candidate and len(pages_visited) < max_pages:
                logger.info(
                    "Blocked duplicate URL '%s'; switching to unvisited '%s'.",
                    requested_url,
                    next_candidate,
                )
                return {
                    **tracking,
                    "plan_steps": plan_steps,
                    "candidate_urls": candidate_urls,
                    "needs_replan": False,
                    "replan_count": replan_count,
                    "replan_history": replan_history,
                    "recovery_events": recovery_events,
                    "current_action": f"Navigating to {next_candidate}",
                    "next_decision": "call_tool",
                    "pending_action": {
                        "tool_name": "browser_navigate",
                        "arguments": {"url": next_candidate},
                        "reason": f"Visit unvisited URL {next_candidate}.",
                        "is_approved": False,
                    },
                }
            logger.info(
                "Blocked duplicate URL '%s'; no unvisited URLs remain.",
                requested_url,
            )
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": "Verifying results",
                "next_decision": "finish",
                "pending_action": None,
            }

        if len(pages_visited) >= max_pages:
            limit_msg = f"Reached maximum research page limit ({max_pages} pages)."
            logger.info("%s Moving to verification.", limit_msg)
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": "Verifying results (page limit reached)",
                "next_decision": "finish",
                "limit_reached_reason": limit_msg,
                "pending_action": None,
            }

    return {
        **tracking,
        "plan_steps": plan_steps,
        "candidate_urls": candidate_urls,
        "needs_replan": False,
        "replan_count": replan_count,
        "replan_history": replan_history,
        "recovery_events": recovery_events,
        "current_action": f"Executing {parsed.tool_name}",
        "next_decision": "call_tool",
        "pending_action": {
            "tool_name": parsed.tool_name,
            "arguments": parsed_args,
            "reason": parsed.reason,
            "is_approved": False,
        },
    }


def approval_node(state: ExecutionState) -> dict[str, Any]:
    """
    Human-in-the-Loop Approval Node:
    Calls LangGraph `interrupt()` to pause workflow persistence in PostgreSQL
    until the task owner explicitly approves or rejects the action.
    """
    pending = state.get("pending_approval") or {
        "action_name": "sensitive_action",
        "action_description": state.get("approval_reason") or "Sensitive action requires approval.",
        "action_arguments": {},
    }

    interrupt_payload = {
        "action_name": pending["action_name"],
        "action_description": pending["action_description"],
        "action_arguments": sanitize_arguments_for_storage(
            pending.get("action_arguments") or {}
        ),
        "current_url": state.get("current_url"),
    }

    logger.info(
        "Pausing LangGraph workflow for human approval (action=%s).",
        interrupt_payload["action_name"],
    )
    decision = interrupt(interrupt_payload)

    approved = bool(isinstance(decision, dict) and decision.get("approved"))
    decision_reason = (
        str(decision.get("decision_reason") or "").strip()
        if isinstance(decision, dict)
        else ""
    )
    action_name = (
        str(decision.get("action_name") or pending["action_name"])
        if isinstance(decision, dict)
        else pending["action_name"]
    )
    action_arguments = (
        dict(decision.get("action_arguments") or {})
        if isinstance(decision, dict)
        else dict(pending.get("action_arguments") or {})
    )

    executed_steps = list(state.get("executed_steps", []))

    if not approved:
        reason_text = decision_reason or "Rejected by user."
        logger.warning("Approval rejected for action '%s': %s", action_name, reason_text)
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": f"Human approval for '{action_name}'",
                "status": "rejected",
                "result": f"Action rejected by user: {reason_text}",
            }
        )
        updated_subtasks = _update_next_subtask_status(
            state.get("subtasks") or [],
            kind="approval",
            new_status="failed",
            result_note=f"Rejected: {reason_text}",
        )
        return {
            **_sync_subtask_tracking(updated_subtasks),
            "current_action": f"Action '{action_name}' rejected by user",
            "next_decision": "rejected",
            "final_status": "rejected",
            "verified": False,
            "final_answer": f"Action '{action_name}' was rejected by the user ({reason_text}). No sensitive action was executed.",
            "executed_steps": executed_steps,
            "pending_approval": None,
            "pending_action": None,
        }

    logger.info("Approval granted by user for action '%s'.", action_name)
    executed_steps.append(
        {
            "step_number": len(executed_steps) + 1,
            "description": f"Human approval granted for '{action_name}'",
            "status": "approved",
            "result": decision_reason or "Approved by user.",
        }
    )

    if action_name in (ALLOWED_BROWSER_TOOLS + APPROVAL_GATED_BROWSER_TOOLS):
        return {
            "current_action": f"Executing approved action: {action_name}",
            "next_decision": "execute_approved",
            "executed_steps": executed_steps,
            "pending_approval": None,
            "pending_action": {
                "tool_name": action_name,
                "arguments": action_arguments,
                "reason": pending["action_description"],
                "is_approved": True,
            },
        }

    blocked_msg = (
        f"Approval for '{action_name}' was recorded, but automated execution of external "
        f"side-effect actions ('{action_name}') is disabled in this environment."
    )
    logger.info(blocked_msg)
    executed_steps.append(
        {
            "step_number": len(executed_steps) + 1,
            "description": f"Safety check for '{action_name}'",
            "status": "completed",
            "result": blocked_msg,
        }
    )
    return {
        "next_decision": "approved_no_executor",
        "verified": True,
        "final_status": "completed",
        "final_answer": blocked_msg,
        "executed_steps": executed_steps,
        "pending_approval": None,
        "pending_action": None,
    }


async def action_node(
    state: ExecutionState,
    config: RunnableConfig,
) -> dict[str, Any]:
    """
    Action Node:
    Validates arguments against discovered MCP schemas and executes the tool,
    recording structured error types (timeout, invalid_url, browser_error) for recovery.
    """
    pending = state.get("pending_action") or {}
    tool_name = pending.get("tool_name", "")
    arguments = pending.get("arguments") or {}
    reason = pending.get("reason", f"Execute {tool_name}")
    is_approved = bool(pending.get("is_approved"))

    mcp_session: PlaywrightMCPSession = config["configurable"]["mcp_session"]
    logger.info("Browser tool selected: %s (approved=%s)", tool_name, is_approved)

    next_op_count = state["operation_count"] + 1

    try:
        if is_approved:
            if (
                not mcp_session.has_navigated
                and state.get("current_url")
                and tool_name != "browser_navigate"
            ):
                logger.info(
                    "Restoring browser page '%s' in resumed session before approved action.",
                    state["current_url"],
                )
                await mcp_session.call_allowed_tool(
                    "browser_navigate",
                    {"url": state["current_url"]},
                )
                await mcp_session.call_allowed_tool("browser_snapshot", {})
            obs = await mcp_session.call_approved_tool(tool_name, arguments)
        else:
            obs = await mcp_session.call_allowed_tool(tool_name, arguments)

        obs["reason"] = reason
        obs["error_type"] = None if obs.get("success") else "empty_or_error"
        return {
            "operation_count": next_op_count,
            "last_observation": obs,
            "pending_action": None,
        }
    except PermissionError as exc:
        logger.warning("Approval required for blocked tool '%s': %s", tool_name, exc)
        return {
            "operation_count": next_op_count,
            "last_observation": {
                "tool_name": tool_name,
                "arguments": arguments,
                "reason": reason,
                "success": False,
                "is_error": True,
                "approval_required": True,
                "error_type": "approval_required",
                "content": str(exc),
            },
            "pending_action": None,
        }
    except (asyncio.TimeoutError, TimeoutError):
        logger.warning("MCP tool '%s' timed out.", tool_name)
        return {
            "operation_count": next_op_count,
            "last_observation": {
                "tool_name": tool_name,
                "arguments": arguments,
                "reason": reason,
                "success": False,
                "is_error": True,
                "approval_required": False,
                "error_type": "timeout",
                "content": f"Timeout while executing '{tool_name}'.",
            },
            "pending_action": None,
        }
    except ValueError as exc:
        logger.warning("Validation error for '%s': %s", tool_name, exc)
        return {
            "operation_count": next_op_count,
            "last_observation": {
                "tool_name": tool_name,
                "arguments": arguments,
                "reason": reason,
                "success": False,
                "is_error": True,
                "approval_required": False,
                "error_type": "invalid_url",
                "content": str(exc),
            },
            "pending_action": None,
        }
    except Exception as exc:
        logger.error("MCP tool execution error (%s: %s).", type(exc).__name__, exc)
        return {
            "operation_count": next_op_count,
            "last_observation": {
                "tool_name": tool_name,
                "arguments": arguments,
                "reason": reason,
                "success": False,
                "is_error": True,
                "approval_required": False,
                "error_type": "browser_error",
                "content": f"Tool execution error: {exc}",
            },
            "pending_action": None,
        }


def _has_inline_snapshot(content: str) -> bool:
    """Return True when tool output already contains an embedded YAML snapshot."""
    if not content:
        return False
    yaml_match = re.search(
        r"###\s*Snapshot\s*```ya?ml\s*([\s\S]+?)```",
        content,
        re.IGNORECASE,
    )
    return bool(yaml_match and len(yaml_match.group(1).strip()) >= 80)


def _apply_snapshot_intelligence(
    *,
    state: ExecutionState,
    content: str,
    current_url: str | None,
    discovered_links: list[dict[str, str]],
    form_elements: list[dict[str, str]],
    extracted_records: list[dict[str, Any]],
    candidate_urls: list[str],
    pages_visited: list[str],
) -> tuple[list[dict[str, Any]], dict[str, Any] | None]:
    """
    Extract links, form elements, and structured research records from page snapshot text.
    Returns `(updated_extracted_records, optional_login_action)`.
    """
    page_links = extract_links_from_snapshot(content, base_url=current_url)
    seen_link_urls = {d["url"] for d in discovered_links}
    for link in page_links:
        if link["url"] not in seen_link_urls:
            discovered_links.append(link)
            seen_link_urls.add(link["url"])

    new_form_elements = extract_form_elements_from_snapshot(content)
    existing_refs = {e.get("ref") for e in form_elements if e.get("ref")}
    for fe in new_form_elements:
        if fe.get("ref") and fe["ref"] not in existing_refs:
            form_elements.append(fe)
            existing_refs.add(fe["ref"])

    if new_form_elements and LOGIN_PATTERN.search(state["task"]):
        first_input = next(
            (e for e in new_form_elements if e.get("type") == "input"),
            None,
        )
        if first_input:
            username_match = re.search(
                r"username\s+(?:is\s+)?(\S+)", state["task"], re.IGNORECASE
            )
            credential_value = (
                username_match.group(1)
                if username_match
                else first_input.get("description", "")[:50]
            )
            return extracted_records, {
                "ref": first_input["ref"],
                "value": credential_value,
            }

    if (
        is_multi_page_research_task(state["task"])
        or is_excel_report_requested(state["task"])
        or is_email_workflow_requested(state["task"])
    ):
        extraction = extract_page_records(
            task_description=state["task"],
            page_url=current_url or "",
            snapshot_text=content,
            discovered_links=page_links,
            existing_records=extracted_records,
        )
        observed_emails = extract_verified_emails_from_text(content)
        page_recs = list(extraction.get("records", []))
        if observed_emails and page_recs:
            for rec in page_recs:
                if not rec.get("contact_email"):
                    rec["contact_email"] = observed_emails[0]
        elif observed_emails and not page_recs:
            page_recs = [
                {
                    "contact_email": observed_emails[0],
                    "source_url": current_url or "",
                }
            ]
        extracted_records = deduplicate_records(extracted_records + page_recs)

        if is_multi_page_research_task(state["task"]) and not extraction.get(
            "enough_information"
        ):
            for next_url in extraction.get("relevant_next_urls", []):
                if (
                    not is_duplicate_url(next_url, pages_visited)
                    and not is_duplicate_url(next_url, candidate_urls)
                ):
                    candidate_urls.append(next_url)

    return extracted_records, None


def observation_node(state: ExecutionState) -> dict[str, Any]:
    """
    Observation Node:
    Processes browser results, detects empty snapshots/timeouts/invalid URLs,
    extracts links & deduplicated records with source URLs, executes bounded retries,
    updates subtask status, and triggers bounded replanning when needed.
    """
    obs = dict(state.get("last_observation") or {})
    observations = list(state.get("observations", []))
    executed_steps = list(state.get("executed_steps", []))
    pages_visited = list(state.get("pages_visited") or [])
    failed_urls = list(state.get("failed_urls") or [])
    candidate_urls = list(state.get("candidate_urls") or [])
    discovered_links = list(state.get("discovered_links") or [])
    form_elements = list(state.get("form_elements") or [])
    extracted_records = list(state.get("extracted_records") or [])
    recovery_events = list(state.get("recovery_events") or [])
    subtasks = [dict(st) for st in (state.get("subtasks") or [])]

    step_num = len(executed_steps) + 1
    tool_name = obs.get("tool_name", "unknown")
    args = obs.get("arguments") or {}
    reason = obs.get("reason") or f"Execute {tool_name}"
    success = bool(obs.get("success"))
    content = obs.get("content", "")
    error_type = obs.get("error_type")

    if obs.get("approval_required"):
        return {
            "observations": observations,
            "executed_steps": executed_steps,
            "form_elements": form_elements,
            "next_decision": "approval_required",
            "current_action": f"Awaiting human approval ({tool_name})",
            "approval_reason": content,
            "pending_approval": {
                "action_name": tool_name,
                "action_description": reason,
                "action_arguments": sanitize_arguments_for_storage(args),
            },
        }

    # Treat an empty snapshot explicitly as a structured empty_snapshot failure.
    if tool_name == "browser_snapshot" and _is_empty_snapshot(content):
        success = False
        error_type = "empty_snapshot"
        content = content.strip() or "Browser snapshot returned empty page content."
        obs["success"] = False
        obs["error_type"] = error_type
        obs["content"] = content
    elif tool_name == "browser_snapshot" and _is_access_blocked_snapshot(content):
        success = False
        error_type = "access_blocked"
        content = "Website blocked automated browsing (HTTP 403 / anti-bot check); skipping to next source."
        obs["success"] = False
        obs["error_type"] = error_type
        obs["content"] = content

    logger.info(
        "Browser observation analyzed for step %d (%s, success=%s, error_type=%s).",
        step_num,
        tool_name,
        success,
        error_type,
    )

    current_url = state.get("current_url")
    needs_snapshot = bool(state.get("needs_snapshot"))

    if tool_name == "browser_navigate":
        raw_target = str(args.get("url") or "").strip()
        norm_target = normalize_url(raw_target)
        step_desc = f"Navigate to {raw_target or 'URL'}"
        obs["source_url"] = norm_target or raw_target

        if success and norm_target:
            current_url = norm_target
            if norm_target not in pages_visited:
                pages_visited.append(norm_target)
            candidate_urls = [
                u for u in candidate_urls if normalize_url(u) != norm_target
            ]
            if _is_access_blocked_snapshot(content):
                success = False
                error_type = "access_blocked"
                content = "Website blocked automated browsing (HTTP 403 / anti-bot check); skipping to next source."
                obs["success"] = False
                obs["error_type"] = error_type
                obs["content"] = content
                needs_snapshot = False
            elif _has_inline_snapshot(content):
                needs_snapshot = False
                extracted_records, login_action = _apply_snapshot_intelligence(
                    state=state,
                    content=content,
                    current_url=current_url,
                    discovered_links=discovered_links,
                    form_elements=form_elements,
                    extracted_records=extracted_records,
                    candidate_urls=candidate_urls,
                    pages_visited=pages_visited,
                )
                if login_action is not None:
                    observations.append(obs)
                    executed_steps.append(
                        {
                            "step_number": step_num,
                            "description": step_desc,
                            "status": "completed",
                            "result": content[:3000],
                        }
                    )
                    return {
                        **_sync_subtask_tracking(subtasks),
                        "current_action": f"Proposing credential entry on field {login_action['ref']}",
                        "current_url": current_url,
                        "needs_snapshot": False,
                        "needs_replan": False,
                        "last_failure_reason": None,
                        "pages_visited": pages_visited,
                        "candidate_urls": candidate_urls,
                        "discovered_links": discovered_links,
                        "form_elements": form_elements,
                        "extracted_records": extracted_records,
                        "recovery_events": recovery_events,
                        "observations": observations,
                        "executed_steps": executed_steps,
                        "retry_count": 0,
                        "next_decision": "call_tool",
                        "pending_action": {
                            "tool_name": "browser_type",
                            "arguments": {
                                "target": login_action["ref"],
                                "text": login_action["value"],
                            },
                            "reason": "Enter username/credential into detected input field.",
                            "is_approved": False,
                        },
                    }
                subtasks = _update_next_subtask_status(
                    subtasks,
                    kind="browser",
                    new_status="completed",
                    result_note=f"Navigated & captured {current_url}.",
                )
            else:
                needs_snapshot = True
        else:
            needs_snapshot = False
            candidate_urls = [
                u
                for u in candidate_urls
                if normalize_url(u) != norm_target and u != raw_target
            ]
    elif tool_name == "browser_snapshot":
        step_desc = f"Run browser_snapshot: {reason}"
        obs["source_url"] = current_url or ""
        needs_snapshot = False

        if success and content.strip():
            extracted_records, login_action = _apply_snapshot_intelligence(
                state=state,
                content=content,
                current_url=current_url,
                discovered_links=discovered_links,
                form_elements=form_elements,
                extracted_records=extracted_records,
                candidate_urls=candidate_urls,
                pages_visited=pages_visited,
            )
            if login_action is not None:
                observations.append(obs)
                executed_steps.append(
                    {
                        "step_number": step_num,
                        "description": step_desc,
                        "status": "completed",
                        "result": content[:3000],
                    }
                )
                return {
                    **_sync_subtask_tracking(subtasks),
                    "current_action": f"Proposing credential entry on field {login_action['ref']}",
                    "current_url": current_url,
                    "needs_snapshot": False,
                    "needs_replan": False,
                    "last_failure_reason": None,
                    "pages_visited": pages_visited,
                    "candidate_urls": candidate_urls,
                    "discovered_links": discovered_links,
                    "form_elements": form_elements,
                    "extracted_records": extracted_records,
                    "recovery_events": recovery_events,
                    "observations": observations,
                    "executed_steps": executed_steps,
                    "retry_count": 0,
                    "next_decision": "call_tool",
                    "pending_action": {
                        "tool_name": "browser_type",
                        "arguments": {
                            "target": login_action["ref"],
                            "text": login_action["value"],
                        },
                        "reason": "Enter username/credential into detected input field.",
                        "is_approved": False,
                    },
                }

            subtasks = _update_next_subtask_status(
                subtasks,
                kind="browser",
                new_status="completed",
                result_note=f"Captured & inspected {current_url or 'page'}.",
            )
            subtasks = _mark_recovered_browser_subtasks(subtasks)
    else:
        step_desc = f"Run {tool_name}: {reason}"
        obs["source_url"] = current_url or ""
        if success:
            subtasks = _update_next_subtask_status(
                subtasks,
                kind="approval" if tool_name in APPROVAL_GATED_BROWSER_TOOLS else "any",
                new_status="completed",
                result_note=f"Executed {tool_name}.",
            )

    observations.append(obs)
    executed_steps.append(
        {
            "step_number": step_num,
            "description": step_desc,
            "status": "completed" if success else "failed",
            "result": content or "No output returned from browser tool.",
        }
    )

    if not success:
        failed_url = str(args.get("url") or current_url or "unknown")
        # If a navigated page turned out to be 403/access-blocked, free its pages_visited slot so healthy backup sites can run.
        if error_type == "access_blocked" and current_url:
            norm_blocked = normalize_url(current_url)
            pages_visited = [u for u in pages_visited if normalize_url(u) != norm_blocked]
            if norm_blocked and norm_blocked not in failed_urls:
                failed_urls.append(norm_blocked)
        can_retry = (
            error_type not in ("invalid_url", "access_blocked")
            and state["retry_count"] < MAX_RETRY_COUNT
            and state["operation_count"] < state["max_operations"]
        )
        if can_retry:
            recovery_events.append(
                {
                    "step_number": step_num,
                    "url": failed_url,
                    "error": f"[{error_type or 'error'}] {content or 'Operation failed'}",
                    "recovery": f"Retrying {tool_name} once (attempt {state['retry_count'] + 1}/{MAX_RETRY_COUNT}).",
                }
            )
            logger.info("Retrying failed browser tool '%s' (%s).", tool_name, error_type)
            return {
                **_sync_subtask_tracking(subtasks),
                "current_action": f"Retrying {tool_name}",
                "current_url": current_url,
                "needs_snapshot": needs_snapshot,
                "pages_visited": pages_visited,
                "candidate_urls": candidate_urls,
                "discovered_links": discovered_links,
                "form_elements": form_elements,
                "extracted_records": extracted_records,
                "recovery_events": recovery_events,
                "observations": observations,
                "executed_steps": executed_steps,
                "retry_count": state["retry_count"] + 1,
                "last_failure_reason": content,
                "pending_action": {
                    "tool_name": tool_name,
                    "arguments": args,
                    "reason": reason,
                    "is_approved": tool_name in APPROVAL_GATED_BROWSER_TOOLS,
                },
                "next_decision": "retry",
            }

        # Record failed URL so decision_node never loops back to an unreachable site.
        if tool_name == "browser_navigate":
            norm_failed = normalize_url(failed_url)
            if norm_failed and norm_failed not in failed_urls:
                failed_urls.append(norm_failed)
            elif failed_url and failed_url not in failed_urls:
                failed_urls.append(failed_url)

        # Mark the active subtask failed when retries are exhausted or URL is invalid.
        subtasks = _update_next_subtask_status(
            subtasks,
            kind="browser",
            new_status="failed",
            result_note=content or f"Failed at {failed_url}",
        )
        has_next = bool(next_unvisited_candidate(candidate_urls, pages_visited + failed_urls))
        can_replan = int(state.get("replan_count") or 0) < MAX_REPLAN_COUNT
        fallback_note = (
            "Switching to next queued candidate URL."
            if has_next
            else (
                "Triggering bounded adaptive replanning for alternative safe approach."
                if can_replan
                else "No further retries or replanning attempts left; proceeding to honest verification."
            )
        )
        recovery_events.append(
            {
                "step_number": step_num,
                "url": failed_url,
                "error": f"[{error_type or 'error'}] {content or 'Operation failed'}",
                "recovery": fallback_note,
            }
        )
        logger.warning("Error recorded for '%s': %s", failed_url, fallback_note)
        return {
            **_sync_subtask_tracking(subtasks),
            "current_action": fallback_note,
            "current_url": current_url,
            "needs_snapshot": needs_snapshot,
            "needs_replan": (not has_next and can_replan),
            "last_failure_reason": content or f"{error_type} on {failed_url}",
            "pages_visited": pages_visited,
            "failed_urls": failed_urls,
            "candidate_urls": candidate_urls,
            "discovered_links": discovered_links,
            "form_elements": form_elements,
            "extracted_records": extracted_records,
            "recovery_events": recovery_events,
            "retry_count": 0,
            "observations": observations,
            "executed_steps": executed_steps,
            "next_decision": "continue",
        }

    return {
        **_sync_subtask_tracking(subtasks),
        "current_action": f"Processed {tool_name} observation",
        "current_url": current_url,
        "needs_snapshot": needs_snapshot,
        "needs_replan": False,
        "last_failure_reason": None,
        "pages_visited": pages_visited,
        "candidate_urls": candidate_urls,
        "discovered_links": discovered_links,
        "form_elements": form_elements,
        "extracted_records": extracted_records,
        "recovery_events": recovery_events,
        "retry_count": 0,
        "observations": observations,
        "executed_steps": executed_steps,
        "next_decision": "continue",
    }


def verification_node(state: ExecutionState) -> dict[str, Any]:
    """
    Verification Node:
    Audits gathered observations, subtask completion, duplicate removal, source URLs,
    and honest partial vs complete outcome using Qwen 2.5 7B.
    """
    checks = _audit_verification_checks(state)
    successful_obs = [obs for obs in state.get("observations", []) if obs.get("success")]
    subtasks = list(state.get("subtasks") or [])

    if is_direct_compose_only_email_task(state["task"]) and not successful_obs:
        ready_msg = "Direct email compose task understood; generating editable email draft for your approval."
        checks["output_matches_request"] = True
        subtasks = [{**st, "requires_browser": False} for st in subtasks]
        return {
            **_sync_subtask_tracking(subtasks),
            "current_action": "Preparing email draft",
            "verified": True,
            "verification_reason": ready_msg,
            "verification_checks": checks,
            "final_status": "completed",
            "final_answer": ready_msg,
        }

    if not successful_obs:
        reason = (
            state.get("verification_reason")
            or state.get("last_failure_reason")
            or "No successful browser observations were gathered to complete the task."
        )
        logger.warning("Verification result: failed (%s).", reason)
        checks["output_matches_request"] = False
        return {
            **_sync_subtask_tracking(subtasks),
            "current_action": "Verification failed",
            "verified": False,
            "verification_reason": reason,
            "verification_checks": checks,
            "final_status": "failed",
            "final_answer": reason,
        }

    has_failed_subtask = bool(state.get("failed_subtasks")) or any(
        st.get("status") == "failed" for st in subtasks
    )
    # A failed/blocked source that was replaced by a healthy source is recovered,
    # so it must not downgrade an otherwise complete result to partial.
    failure_recovered = (
        has_failed_subtask
        and bool(successful_obs)
        and not checks.get("count_shortfall")
        and not state.get("limit_reached_reason")
    )
    is_partial_evidence = (
        (has_failed_subtask and not failure_recovered)
        or bool(checks.get("count_shortfall"))
        or bool(state.get("limit_reached_reason"))
    )
    report_requested = bool(state.get("report_requested")) or is_excel_report_requested(
        state["task"]
    )
    excel_rule = (
        "- The task requests an Excel report. AgentX generates and verifies it right after this step; do not mark the task incomplete because the file is not created yet.\n"
        if report_requested
        else ""
    )

    sorted_records = rank_records_by_salary(
        state["task"], list(state.get("extracted_records") or [])
    )
    if sorted_records != list(state.get("extracted_records") or []):
        logger.info("Ranked %d extracted records by salary for the task.", len(sorted_records))

    llm = _create_llm()
    obs_payload = [
        {
            "tool_name": obs["tool_name"],
            "source_url": obs.get("source_url") or (obs.get("arguments") or {}).get("url") or "",
            "content": (strip_playwright_boilerplate(obs["content"]) or obs["content"])[:4000],
        }
        for obs in successful_obs[-6:]
    ]

    system_prompt = (
        "You are AgentX's Verification Agent.\n"
        "Audit the task objective against the observations, extracted records, source URLs, and recovery log.\n"
        "Rules:\n"
        "- Base `final_answer` and `verification_reason` strictly on `extracted_records` and the observations. Never add facts that are not present.\n"
        "- When `extracted_records` is not empty, use it as the primary data and keep its order. Answer with the exact count the task asks for.\n"
        "- Do not paste raw browser snapshots or page markup into `final_answer`.\n"
        "- In `verification_reason`, state what was completed, any blocked or missing parts, and the source URLs.\n"
        "- Set `verified=true` only when the requested result was collected and is supported by the observations.\n"
        "- Never claim missing items were found.\n"
        f"{excel_rule}"
        "Respond ONLY with valid JSON matching:\n"
        "{\n"
        '  "verified": true or false,\n'
        '  "verification_reason": "what succeeded, any missing or blocked parts, and source attribution",\n'
        '  "final_answer": "accurate user-facing summary based strictly on the records and observations (note partial results if incomplete)"\n'
        "}"
    )
    user_prompt = json.dumps(
        {
            "task": state["task"],
            "required_output": state.get("required_output", ""),
            "pages_visited": state.get("pages_visited", []),
            "failed_subtasks": state.get("failed_subtasks", []),
            "recovery_events": state.get("recovery_events", []),
            "extracted_records": deduplicate_records(sorted_records)[:15],
            "audit_checks": checks,
            "limit_reached_reason": state.get("limit_reached_reason"),
            "observations": obs_payload,
        },
        ensure_ascii=False,
    )

    response = llm.invoke(
        [
            SystemMessage(content=system_prompt),
            HumanMessage(content=user_prompt),
        ]
    )
    raw_text = (
        response.content
        if isinstance(response.content, str)
        else str(response.content)
    )

    try:
        parsed = VerificationOutputSchema.model_validate(
            json.loads(_extract_json_object(raw_text))
        )
        final_answer = parsed.final_answer.strip()
        verification_reason = parsed.verification_reason.strip()
        if state.get("limit_reached_reason"):
            final_answer = f"{final_answer}\n\nLimit Note: {state['limit_reached_reason']}"

        if parsed.verified and not is_partial_evidence:
            resolved_status = "completed"
        elif parsed.verified or successful_obs:
            resolved_status = "partial" if is_partial_evidence else "completed"
        else:
            resolved_status = "failed"

        if resolved_status == "partial" and "partial" not in final_answer.lower():
            final_answer = f"Partial completion notice: Some requested sources or counts were incomplete.\n\n{final_answer}"

        logger.info(
            "Verification result: status=%s, verified=%s (%s).",
            resolved_status,
            parsed.verified,
            verification_reason,
        )
        return {
            **_sync_subtask_tracking(subtasks),
            "current_action": f"Verification {resolved_status}",
            "verified": parsed.verified and resolved_status == "completed",
            "verification_reason": verification_reason,
            "verification_checks": checks,
            "extracted_records": sorted_records,
            "final_status": resolved_status,
            "final_answer": final_answer,
        }
    except (json.JSONDecodeError, ValidationError):
        fallback_content = successful_obs[-1].get("content", "")
        resolved_status = "partial" if is_partial_evidence else "completed"
        logger.warning("Verification JSON parsing failed; returning observed browser summary.")
        records_count = len(deduplicate_records(state.get("extracted_records", [])))
        page_summary = summarize_browser_output(fallback_content)
        fallback_answer = (
            f"Task ended with status: {resolved_status}. "
            f"The AI summary was not generated for this run. "
            f"Collected records: {records_count}."
        )
        if page_summary:
            fallback_answer = f"{fallback_answer}\n\n{page_summary}"
        return {
            **_sync_subtask_tracking(subtasks),
            "current_action": f"Verification {resolved_status}",
            "verified": resolved_status == "completed",
            "verification_reason": "Browser page content was captured and audited.",
            "verification_checks": checks,
            "final_status": resolved_status,
            "final_answer": fallback_answer[:1500],
        }


def report_node(state: ExecutionState) -> dict[str, Any]:
    """
    Report Node (Phases 5, 8 & 10):
    When Excel is requested and useful data was collected (`completed` or `partial`),
    generates a formatted `.xlsx` workbook, reopens it via openpyxl to verify readability,
    and updates `verification_checks` and Excel subtask status.
    """
    if state.get("final_status") not in ("completed", "partial") or not is_excel_report_requested(
        state["task"]
    ):
        return {
            "report_requested": False,
            "generated_report": None,
            "report_message": None,
        }

    executed_steps = list(state.get("executed_steps", []))
    subtasks = list(state.get("subtasks") or [])
    checks = dict(state.get("verification_checks") or {})
    user_id = state.get("user_id")
    task_id = state.get("task_id")

    excel_input, skip_reason = extract_structured_report_data(
        state["task"],
        state.get("observations", []),
        collected_records=state.get("extracted_records", []),
    )

    if excel_input is None:
        message = (
            skip_reason
            or "No sufficient structured data was available to generate an Excel report."
        )
        checks["excel_reopened_and_readable"] = False
        subtasks = _update_next_subtask_status(
            subtasks, kind="excel", new_status="failed", result_note=message
        )
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": "Prepare Excel report",
                "status": "failed",
                "result": message,
            }
        )
        updated_answer = f"{state.get('final_answer', '').strip()}\n\nExcel Report: {message}".strip()
        next_status = "partial" if state.get("final_status") == "completed" else state.get("final_status")
        return {
            **_sync_subtask_tracking(subtasks),
            "verification_checks": checks,
            "final_status": next_status,
            "verified": False,
            "report_requested": True,
            "generated_report": None,
            "report_message": message,
            "executed_steps": executed_steps,
            "final_answer": updated_answer,
        }

    if user_id is None or task_id is None:
        return {
            "report_requested": True,
            "generated_report": None,
            "report_message": "Excel report data extracted, ready for user-scoped saving.",
        }

    try:
        report_meta = generate_excel_report(
            user_id=user_id,
            task_id=task_id,
            report_input=excel_input,
        )
        # Phase 10: Reopen saved workbook with openpyxl to verify it is readable.
        saved_path = resolve_report_file_path(user_id, report_meta["relative_path"])
        wb = openpyxl.load_workbook(saved_path, read_only=True, data_only=True)
        try:
            active_sheet = wb.active
            sheet_ok = active_sheet is not None and active_sheet.max_row >= 2
        finally:
            wb.close()

        if not sheet_ok:
            raise ValueError("Generated Excel workbook opened empty after saving.")

        checks["excel_reopened_and_readable"] = True
        step_msg = (
            f"Generated & verified Excel workbook '{report_meta['filename']}' "
            f"({report_meta['row_count']} rows, {report_meta['column_count']} columns)."
        )
        subtasks = _update_next_subtask_status(
            subtasks, kind="excel", new_status="completed", result_note=step_msg
        )
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": "Generate and verify formatted Excel report",
                "status": "completed",
                "result": step_msg,
            }
        )
        updated_answer = f"{state.get('final_answer', '').strip()}\n\nExcel Report: {step_msg}".strip()
        verification_reason = state.get("verification_reason") or ""
        if verification_reason and "excel" not in verification_reason.lower():
            verification_reason = (
                f"{verification_reason} The requested Excel report was generated and verified."
            ).strip()
        return {
            **_sync_subtask_tracking(subtasks),
            "verification_reason": verification_reason,
            "verification_checks": checks,
            "report_requested": True,
            "generated_report": report_meta,
            "report_message": step_msg,
            "executed_steps": executed_steps,
            "final_answer": updated_answer,
        }
    except Exception as exc:
        logger.error("Excel generation failed in report_node (%s: %s).", type(exc).__name__, exc)
        err_msg = f"Could not generate/verify Excel report: {exc}"
        checks["excel_reopened_and_readable"] = False
        subtasks = _update_next_subtask_status(
            subtasks, kind="excel", new_status="failed", result_note=err_msg
        )
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": "Generate formatted Excel report",
                "status": "failed",
                "result": err_msg,
            }
        )
        return {
            **_sync_subtask_tracking(subtasks),
            "verification_checks": checks,
            "final_status": "partial",
            "verified": False,
            "report_requested": True,
            "generated_report": None,
            "report_message": err_msg,
            "executed_steps": executed_steps,
        }


def email_draft_node(state: ExecutionState) -> dict[str, Any]:
    """
    Email Draft Node (Phase 11):
    Runs ONLY when the user's task requested preparing/applying by email and valid web
    observations exist. Generates editable `EmailDraft` records in PostgreSQL for
    explicit user review & confirmation — NEVER sends emails automatically.
    """
    if state.get("final_status") not in ("completed", "partial") or not state.get("email_requested"):
        return {"generated_email_drafts": []}

    # Do not generate email drafts when browser subtasks are incomplete —
    # the task likely needs web interaction first (e.g. login), not email.
    subtasks = list(state.get("subtasks") or [])
    incomplete_browser = [
        st for st in subtasks
        if st.get("requires_browser") and st.get("status") not in ("completed", "failed")
    ]
    successful_obs = [o for o in state.get("observations", []) if o.get("success")]
    if (
        incomplete_browser
        and not successful_obs
        and not is_direct_compose_only_email_task(state["task"])
    ):
        return {"generated_email_drafts": []}

    user_id = state.get("user_id")
    task_id = state.get("task_id")
    if user_id is None:
        return {"generated_email_drafts": []}

    executed_steps = list(state.get("executed_steps", []))
    subtasks = list(state.get("subtasks") or [])

    db = SessionLocal()
    try:
        user_row = db.query(User).filter(User.id == user_id).first() if False else None  # noqa
        from database import User as DBUser
        user_row = db.query(DBUser).filter(DBUser.id == user_id).first()
        sender_name = user_row.name if user_row else "AgentX User"

        report_filename = (state.get("generated_report") or {}).get("filename")
        drafts = recommend_and_generate_email_drafts(
            db,
            user_id=user_id,
            task_id=task_id,
            task_description=state["task"],
            extracted_records=list(state.get("extracted_records") or []),
            observations=list(state.get("observations") or []),
            user_memories=list(state.get("user_memories") or []),
            sender_name=sender_name,
            attachment_filename=report_filename,
        )
        draft_summaries = [
            serialize_email_draft(d, db, attachment_filename=report_filename)
            for d in drafts
        ]
        if not draft_summaries:
            step_msg = "Could not generate an email draft for this task."
            return {
                "generated_email_drafts": [],
                "executed_steps": executed_steps,
            }

        step_msg = (
            f"Prepared {len(draft_summaries)} editable email draft(s). "
            f"Review and click 'Approve & Send Email' below to send via Gmail, or 'Discard' to cancel."
        )
        subtasks = _update_next_subtask_status(
            subtasks, kind="approval", new_status="in_progress", result_note=step_msg
        )
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": "Prepare personalized email draft for approval",
                "status": "approval_required",
                "result": step_msg,
            }
        )
        base_answer = state.get("final_answer", "").strip()
        if is_direct_compose_only_email_task(state["task"]):
            updated_answer = step_msg
        else:
            updated_answer = f"{base_answer}\n\n{step_msg}".strip()
        return {
            **_sync_subtask_tracking(subtasks),
            "generated_email_drafts": draft_summaries,
            "executed_steps": executed_steps,
            "final_status": "approval_required",
            "approval_reason": step_msg,
            "final_answer": updated_answer,
            "current_action": "Awaiting your email approval to send",
        }
    except Exception as exc:
        logger.warning("Email draft generation failed (%s: %s).", type(exc).__name__, exc)
        err_msg = f"Could not generate email drafts: {exc}"
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": "Prepare personalized email drafts",
                "status": "failed",
                "result": err_msg,
            }
        )
        return {
            "generated_email_drafts": [],
            "executed_steps": executed_steps,
        }
    finally:
        db.close()


def final_node(state: ExecutionState) -> dict[str, Any]:
    """
    Final Node:
    Finalizes remaining subtasks, appends the completion step, and logs final status.
    """
    executed_steps = list(state.get("executed_steps", []))
    final_status = state.get("final_status") or (
        "completed" if state.get("verified") else "failed"
    )
    final_answer = state.get("final_answer") or state.get("verification_reason") or ""

    subtasks = [dict(st) for st in (state.get("subtasks") or [])]
    # A finished task must not keep pending/in-progress subtasks or an active subtask.
    if final_status == "completed":
        for st in subtasks:
            if st.get("status") in ("pending", "in_progress"):
                st["status"] = "completed"
    elif final_status in ("partial", "failed", "rejected", "expired", "cancelled"):
        for st in subtasks:
            if st.get("status") in ("pending", "in_progress"):
                st["status"] = "failed"

    tracking = _sync_subtask_tracking(subtasks)
    if final_status in ("completed", "partial", "failed", "rejected", "expired", "cancelled"):
        tracking["current_subtask"] = None

    executed_steps.append(
        {
            "step_number": len(executed_steps) + 1,
            "description": "Finalize task outcome",
            "status": final_status,
            "result": final_answer,
        }
    )

    if final_status in ("completed", "partial"):
        logger.info(
            "Task finished status=%s (pages=%d/%d, operations=%d/%d, records=%d, replans=%d).",
            final_status,
            len(state.get("pages_visited") or []),
            state.get("max_pages", DEFAULT_MAX_PAGES),
            state["operation_count"],
            state["max_operations"],
            len(state.get("extracted_records") or []),
            int(state.get("replan_count") or 0),
        )
    elif final_status == "approval_required":
        logger.info("Task paused awaiting explicit user email approval.")
    elif final_status == "rejected":
        logger.warning("Task stopped with status=rejected.")
    else:
        logger.error("Task failed (operations_used=%d).", state["operation_count"])

    return {
        **tracking,
        "current_action": f"Finished ({final_status})",
        "final_status": final_status,
        "final_answer": final_answer,
        "executed_steps": executed_steps,
    }


def _route_after_planner(state: ExecutionState) -> str:
    if state.get("next_decision") == "approval_required":
        return "approval_node"
    if (
        not (state.get("candidate_urls") or [])
        and not is_direct_compose_only_email_task(state["task"])
        and (is_multi_page_research_task(state["task"]) or is_email_workflow_requested(state["task"]))
    ):
        return "search_node"
    return "decision_node"


def _route_after_decision(state: ExecutionState) -> str:
    decision = state.get("next_decision")
    if decision == "cancelled":
        return "final_node"
    if decision == "call_tool":
        return "action_node"
    if decision == "approval_required":
        return "approval_node"
    return "verification_node"


def _route_after_observation(state: ExecutionState) -> str:
    decision = state.get("next_decision")
    if decision == "retry":
        return "action_node"
    if decision == "approval_required":
        return "approval_node"
    return "decision_node"


def _route_after_approval(state: ExecutionState) -> str:
    decision = state.get("next_decision")
    if decision == "execute_approved":
        return "action_node"
    return "final_node"


def build_browser_execution_graph(checkpointer=None):
    """Build and compile the Phase 11 multi-tool HITL LangGraph workflow."""
    graph = StateGraph(ExecutionState)

    graph.add_node("planner_node", planner_node)
    graph.add_node("search_node", search_node)
    graph.add_node("decision_node", decision_node)
    graph.add_node("approval_node", approval_node)
    graph.add_node("action_node", action_node)
    graph.add_node("observation_node", observation_node)
    graph.add_node("verification_node", verification_node)
    graph.add_node("report_node", report_node)
    graph.add_node("email_draft_node", email_draft_node)
    graph.add_node("final_node", final_node)

    graph.add_edge(START, "planner_node")
    graph.add_conditional_edges(
        "planner_node",
        _route_after_planner,
        {
            "search_node": "search_node",
            "decision_node": "decision_node",
            "approval_node": "approval_node",
        },
    )
    graph.add_edge("search_node", "decision_node")
    graph.add_conditional_edges(
        "decision_node",
        _route_after_decision,
        {
            "action_node": "action_node",
            "approval_node": "approval_node",
            "verification_node": "verification_node",
            "final_node": "final_node",
        },
    )
    graph.add_conditional_edges(
        "approval_node",
        _route_after_approval,
        {
            "action_node": "action_node",
            "final_node": "final_node",
        },
    )
    graph.add_edge("action_node", "observation_node")
    graph.add_conditional_edges(
        "observation_node",
        _route_after_observation,
        {
            "action_node": "action_node",
            "decision_node": "decision_node",
            "approval_node": "approval_node",
        },
    )
    graph.add_edge("verification_node", "report_node")
    graph.add_edge("report_node", "email_draft_node")
    graph.add_edge("email_draft_node", "final_node")
    graph.add_edge("final_node", END)

    return graph.compile(checkpointer=checkpointer)


postgres_checkpointer = PostgresCheckpointSaver()
browser_execution_graph = build_browser_execution_graph(
    checkpointer=postgres_checkpointer
)


def _format_graph_output(result: dict[str, Any]) -> dict[str, Any]:
    """Normalize LangGraph output, detecting paused __interrupt__ states cleanly."""
    interrupts = result.get("__interrupt__")
    if interrupts:
        first = interrupts[0]
        interrupt_value = getattr(first, "value", first)
        if not isinstance(interrupt_value, dict):
            interrupt_value = {
                "action_name": "sensitive_action",
                "action_description": str(interrupt_value),
                "action_arguments": {},
            }
        return {
            **result,
            "final_status": "approval_required",
            "verified": False,
            "approval_reason": interrupt_value.get("action_description"),
            "final_answer": interrupt_value.get(
                "action_description",
                "Action paused waiting for human approval.",
            ),
            "interrupt_payload": interrupt_value,
        }
    return result


async def _run_browser_execution_async(
    task_description: str,
    existing_plan_steps: list[dict[str, Any]] | None = None,
    max_operations: int = DEFAULT_MAX_OPERATIONS,
    max_pages: int = DEFAULT_MAX_PAGES,
    user_id: int | None = None,
    task_id: int | None = None,
    user_memories: list[dict[str, Any]] | None = None,
    conversation_context: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Open an isolated Playwright MCP session and run the checkpointed LangGraph."""
    bounded_max_ops = min(max(1, max_operations), MAX_ALLOWED_OPERATIONS)
    bounded_max_pages = min(max(1, max_pages), MAX_ALLOWED_PAGES)
    thread_id = get_task_thread_id(task_id)
    clear_thread_checkpoints(thread_id)

    initial_subtasks = normalize_subtasks(existing_plan_steps or [])
    tracking = _sync_subtask_tracking(initial_subtasks)
    base_initial_state: dict[str, Any] = {
        "task": task_description,
        "required_output": "",
        "user_id": user_id,
        "task_id": task_id,
        "user_memories": user_memories or [],
        "conversation_context": conversation_context or [],
        "plan_steps": existing_plan_steps or [],
        **tracking,
        "current_action": "Starting task execution",
        "allowed_tools": [],
        "approval_gated_tools": [],
        "current_url": None,
        "needs_snapshot": False,
        "needs_replan": False,
        "replan_count": 0,
        "replan_history": [],
        "last_failure_reason": None,
        "pages_visited": [],
        "failed_urls": [],
        "candidate_urls": [],
        "discovered_links": [],
        "form_elements": [],
        "extracted_records": [],
        "recovery_events": [],
        "limit_reached_reason": None,
        "max_pages": bounded_max_pages,
        "operation_count": 0,
        "max_operations": bounded_max_ops,
        "retry_count": 0,
        "pending_action": None,
        "pending_approval": None,
        "last_observation": None,
        "observations": [],
        "executed_steps": [],
        "next_decision": "continue",
        "verified": False,
        "verification_reason": "",
        "verification_checks": {},
        "final_status": "running",
        "final_answer": "",
        "approval_reason": None,
        "report_requested": is_excel_report_requested(task_description),
        "generated_report": None,
        "report_message": None,
        "search_results": [],
        "email_requested": is_email_workflow_requested(task_description),
        "generated_email_drafts": [],
    }

    recursion_limit = max(160, bounded_max_ops * 5 + 30)

    if is_direct_compose_only_email_task(task_description):
        result = await browser_execution_graph.ainvoke(
            base_initial_state,
            config={
                "recursion_limit": recursion_limit,
                "configurable": {"thread_id": thread_id},
            },
        )
        return _format_graph_output(result)

    async with PlaywrightMCPSession() as mcp_session:
        initial_state: ExecutionState = {
            **base_initial_state,
            "allowed_tools": mcp_session.get_allowed_tools(),
            "approval_gated_tools": mcp_session.get_approval_gated_tools(),
        }
        result = await browser_execution_graph.ainvoke(
            initial_state,
            config={
                "recursion_limit": recursion_limit,
                "configurable": {
                    "thread_id": thread_id,
                    "mcp_session": mcp_session,
                },
            },
        )
        return _format_graph_output(result)


async def _resume_browser_execution_async(
    *,
    task_id: int,
    approved: bool,
    action_name: str,
    action_arguments: dict[str, Any],
    decision_reason: str | None = None,
) -> dict[str, Any]:
    """Resume a paused LangGraph checkpoint from PostgreSQL using Command(resume=...)."""
    thread_id = get_task_thread_id(task_id)
    resume_payload = {
        "approved": approved,
        "action_name": action_name,
        "action_arguments": action_arguments,
        "decision_reason": decision_reason or "",
    }

    resume_recursion_limit = max(160, MAX_ALLOWED_OPERATIONS * 5 + 30)

    if not approved or action_name not in (
        ALLOWED_BROWSER_TOOLS + APPROVAL_GATED_BROWSER_TOOLS
    ):
        result = await browser_execution_graph.ainvoke(
            Command(resume=resume_payload),
            config={
                "recursion_limit": resume_recursion_limit,
                "configurable": {"thread_id": thread_id},
            },
        )
        return _format_graph_output(result)

    async with PlaywrightMCPSession() as mcp_session:
        result = await browser_execution_graph.ainvoke(
            Command(resume=resume_payload),
            config={
                "recursion_limit": resume_recursion_limit,
                "configurable": {
                    "thread_id": thread_id,
                    "mcp_session": mcp_session,
                },
            },
        )
        return _format_graph_output(result)


def run_browser_execution(
    task_description: str,
    existing_plan_steps: list[dict[str, Any]] | None = None,
    max_operations: int = DEFAULT_MAX_OPERATIONS,
    max_pages: int = DEFAULT_MAX_PAGES,
    user_id: int | None = None,
    task_id: int | None = None,
    user_memories: list[dict[str, Any]] | None = None,
    conversation_context: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Synchronously run the Phase 8-12 multi-page HITL LangGraph + Playwright MCP workflow."""
    bounded_ops, bounded_pages = compute_adaptive_budgets(
        task_description, max_operations, max_pages
    )
    logger.info(
        "Task execution started (max_operations=%d, max_pages=%d).",
        bounded_ops,
        bounded_pages,
    )
    clear_task_cancel(task_id)
    try:
        return run_async_with_mcp_loop(
            lambda: _run_browser_execution_async(
                task_description=task_description,
                existing_plan_steps=existing_plan_steps,
                max_operations=bounded_ops,
                max_pages=bounded_pages,
                user_id=user_id,
                task_id=task_id,
                user_memories=user_memories,
                conversation_context=conversation_context,
            )
        )
    finally:
        clear_task_cancel(task_id)


def resume_browser_execution(
    *,
    task_id: int,
    approved: bool,
    action_name: str,
    action_arguments: dict[str, Any],
    decision_reason: str | None = None,
) -> dict[str, Any]:
    """Synchronously resume a paused LangGraph workflow after a user decision."""
    logger.info(
        "Resuming paused workflow for task_id=%s (approved=%s, action=%s).",
        task_id,
        approved,
        action_name,
    )
    return run_async_with_mcp_loop(
        lambda: _resume_browser_execution_async(
            task_id=task_id,
            approved=approved,
            action_name=action_name,
            action_arguments=action_arguments,
            decision_reason=decision_reason,
        )
    )
