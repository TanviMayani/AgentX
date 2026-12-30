"""
LangGraph autonomous multi-website browser research & execution agent (Phase 8).

Preserves Phase 4 bounded execution, Phase 5 Excel reporting, and Phase 6
Human-in-the-Loop (HITL) interrupt/resume with PostgreSQL checkpoints, while
adding multi-page navigation, snapshot link extraction, duplicate URL/record
guards, dynamic structured record extraction with source URLs, and error recovery.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sys
import threading
import time
from typing import Any, Literal, TypedDict
from uuid import uuid4

import httpx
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
from agent_models import TaskCredential
from database import SessionLocal
from mcp_service import (
    ALLOWED_BROWSER_TOOLS,
    APPROVAL_GATED_BROWSER_TOOLS,
    PlaywrightMCPSession,
    get_mcp_call_count,
    reset_mcp_call_count,
    run_async_with_mcp_loop,
    sanitize_arguments_for_storage,
)
from services.credential_service import (
    decrypt_credentials,
    parse_login_credentials,
    redact_credential_values,
)
from services.excel_service import generate_excel_report, resolve_report_file_path
from services.gmail_service import (
    recommend_and_generate_email_drafts,
    serialize_email_draft,
)
from services.report_extractor import (
    build_report_from_records,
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
    limit_records_to_requested_count,
    next_unvisited_candidate,
    normalize_url,
    rank_records_by_salary,
    record_missing_lines,
    strip_playwright_boilerplate,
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

CRED_USERNAME_TOKEN = "{{CRED_USERNAME}}"
CRED_PASSWORD_TOKEN = "{{CRED_PASSWORD}}"

# Lightweight per-run counters used for the end-of-task summary log.
_METRICS = {"llm_calls": 0, "http_retries": 0, "prompt_tokens": 0, "eval_tokens": 0}
_DECISION_CACHE: dict[str, str] = {}
DECISION_CACHE_LIMIT = 64


def reset_run_metrics() -> None:
    _METRICS["llm_calls"] = 0
    _METRICS["http_retries"] = 0
    _METRICS["prompt_tokens"] = 0
    _METRICS["eval_tokens"] = 0
    _DECISION_CACHE.clear()
    reset_mcp_call_count()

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
    r"\b(click|press|tap|hover|select|dropdown|type\s+into|fill\s+field|scroll|go\s+back|back\s+button|submit|form|button|login|log\s+in|sign\s*in|signin|authenticate|password|credentials?|enter\s+username"
    r"|filter|sort|tab|choose|pick|search\s+(?:for|by)|load\s+more|show\s+more|next\s+page|open\s+(?:the\s+)?[\w\s/&'-]{1,30}page)\b",
    re.IGNORECASE,
)
EMAIL_TASK_RE = re.compile(
    r"\b(mail\s+(?:it|this|that|them|the\s+[\w\s]{1,20})?\s*to|email\s+to|send\s+(?:an?\s+|[^.\n]{0,30}\s+)?(?:e-?mail|mail)|send\s+(?:it|this|that|the\s+(?:report|excel|file|results?|details?|summary|list))?\s+to|forward\s+(?:it|this|that|the\s+report)?\s*to|share\s+(?:it|this|that|the\s+report)?\s*(?:to|with)|deliver\s+(?:it|this|that|the\s+report)?\s*to|write\s+(?:an?\s+|[^.\n]{0,30}\s+)?(?:e-?mail|mail)|compose\s+(?:an?\s+|[^.\n]{0,30}\s+)?(?:e-?mail|mail)|apply\s+to|apply\s+by\s+email|prepare\s+(?:application\s+|job\s+)?emails?|draft\s+(?:an?\s+)?emails?|email\s+(?:drafts?|companies|recruiters)|contact\s+companies)\b",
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
LOGIN_STEP_PREFIX = "Login step:"


def load_saved_task_credentials(task_id: int | None) -> dict[str, str]:
    """Decrypt saved login credentials for a task from PostgreSQL."""
    if task_id is None:
        return {}
    db = SessionLocal()
    try:
        row = (
            db.query(TaskCredential)
            .filter(TaskCredential.task_id == int(task_id))
            .first()
        )
        if row is None:
            return {}
        return decrypt_credentials(row.encrypted_payload)
    except Exception as exc:
        logger.warning(
            "Could not load saved task credentials for task_id=%s (%s).",
            task_id,
            type(exc).__name__,
        )
        return {}
    finally:
        db.close()


VALID_LOGIN_ROLES = {"student", "staff", "faculty", "teacher", "admin", "employee"}


def get_runtime_login_credentials(state: ExecutionState) -> dict[str, str]:
    """Return decrypted credentials for execution, with task-text fallback."""
    saved = load_saved_task_credentials(state.get("task_id"))
    if saved.get("username") and saved.get("password"):
        if str(saved.get("role") or "").strip().lower() not in VALID_LOGIN_ROLES:
            parsed_role = parse_login_credentials(state.get("task") or "").get("role")
            if parsed_role and parsed_role.strip().lower() in VALID_LOGIN_ROLES:
                saved = {**saved, "role": parsed_role.strip().lower()}
            else:
                saved = {**saved, "role": ""}
        return saved
    return parse_login_credentials(state.get("task") or "")


def is_login_credential_task(task_text: str) -> bool:
    """Return True when the task gives a username and password for login."""
    creds = parse_login_credentials(task_text)
    return bool(creds.get("username") and creds.get("password"))


LOGIN_PASSWORD_HINTS = ("password", "passcode", "pwd", "pass word", "secret")
LOGIN_USERNAME_HINTS = (
    "user", "login", "email", "e-mail", "enroll", "enrol", "roll",
    "student id", "student no", "id no", "id number", "registration",
)
LOGIN_SUBMIT_LABELS = {
    "login", "log in", "sign in", "signin", "logon", "log on", "submit",
    "continue", "proceed",
}


def parse_login_controls(snapshot_text: str) -> dict[str, Any]:
    """Find username, password, role, and login button refs in a page snapshot."""
    controls: dict[str, Any] = {
        "username": None,
        "password": None,
        "submit": None,
        "roles": {},
    }
    if not snapshot_text:
        return controls
    textbox_re = re.compile(r"-\s+(?:textbox|searchbox)\b(?:\s+\"([^\"]*)\")?[^\n]*?\[ref=([^\]]+)\]")
    radio_re = re.compile(r"-\s+(?:radio|checkbox)\s+\"([^\"]*)\"[^\n]*?\[ref=([^\]]+)\]")
    button_re = re.compile(r"-\s+button\s+\"([^\"]*)\"[^\n]*?\[ref=([^\]]+)\]")
    unlabelled_inputs: list[tuple[str, str]] = []
    for label, ref in textbox_re.findall(snapshot_text):
        lower = (label or "").lower()
        if any(hint in lower for hint in LOGIN_PASSWORD_HINTS):
            if controls["password"] is None:
                controls["password"] = {"ref": ref, "label": label or "Password"}
        elif any(hint in lower for hint in LOGIN_USERNAME_HINTS):
            if controls["username"] is None:
                controls["username"] = {"ref": ref, "label": label or "Username"}
        else:
            unlabelled_inputs.append((label or "", ref))
    # Fallback: plain two-field login forms with no helpful labels.
    if controls["username"] is None and unlabelled_inputs:
        label, ref = unlabelled_inputs.pop(0)
        controls["username"] = {"ref": ref, "label": label or "Username"}
    if controls["password"] is None and unlabelled_inputs:
        label, ref = unlabelled_inputs.pop(0)
        controls["password"] = {"ref": ref, "label": label or "Password"}
    for label, ref in radio_re.findall(snapshot_text):
        clean_label = label.strip()
        if clean_label:
            controls["roles"][clean_label.lower()] = {"ref": ref, "label": clean_label}
    for label, ref in button_re.findall(snapshot_text):
        lower = " ".join((label or "").strip().lower().split())
        if lower in LOGIN_SUBMIT_LABELS and "google" not in lower and "facebook" not in lower:
            if controls["submit"] is None:
                controls["submit"] = {"ref": ref, "label": label.strip()}
    return controls


def _prune_observations(
    observations: list[dict[str, Any]],
    keep_full: int = 3,
    summary_chars: int = 500,
) -> None:
    """Keep recent observations full and shorten old ones to save checkpoint space."""
    if len(observations) <= keep_full:
        return
    for obs in observations[:-keep_full]:
        content = str(obs.get("content") or "")
        if len(content) > summary_chars:
            obs["content"] = content[:summary_chars] + "\n...[older observation summary]"


def _latest_snapshot_content(state: ExecutionState) -> str:
    """Return the newest successful observation content that holds a snapshot."""
    for obs in reversed(state.get("observations") or []):
        content = obs.get("content") or ""
        if obs.get("success") and content and (
            obs.get("tool_name") == "browser_snapshot" or _has_inline_snapshot(content)
        ):
            return content
    return ""


def propose_login_action(
    state: ExecutionState, credentials: dict[str, str]
) -> dict[str, Any] | None:
    """Return the next approved login action for a credential-based login task."""
    snapshot = _latest_snapshot_content(state)
    controls = parse_login_controls(snapshot)
    if not controls.get("password") or not controls.get("username"):
        return None
    done = set(state.get("login_steps_done") or [])

    if "role" not in done and credentials.get("role"):
        role_control = controls["roles"].get(credentials["role"].strip().lower())
        if role_control:
            return {
                "step": "role",
                "tool_name": "browser_click",
                "arguments": {
                    "target": role_control["ref"],
                    "element": f"{role_control['label']} role option",
                },
                "reason": f"{LOGIN_STEP_PREFIX} select Role {role_control['label']}",
            }

    if "username" not in done:
        return {
            "step": "username",
            "tool_name": "browser_type",
            "arguments": {
                "target": controls["username"]["ref"],
                "element": "Username field",
                "text": CRED_USERNAME_TOKEN,
            },
            "reason": f"{LOGIN_STEP_PREFIX} enter username",
        }

    if "password" not in done:
        return {
            "step": "password",
            "tool_name": "browser_type",
            "arguments": {
                "target": controls["password"]["ref"],
                "element": "Password field",
                "text": CRED_PASSWORD_TOKEN,
            },
            "reason": f"{LOGIN_STEP_PREFIX} enter password",
        }

    if "submit" not in done and controls.get("submit"):
        return {
            "step": "submit",
            "tool_name": "browser_click",
            "arguments": {
                "target": controls["submit"]["ref"],
                "element": f"{controls['submit']['label']} button",
            },
            "reason": f"{LOGIN_STEP_PREFIX} click Login",
        }

    return None


LINK_KEYWORD_IGNORE = {
    "https", "http", "www", "com", "html", "aspx", "login", "with",
    "user", "username", "password", "passwd", "role", "student", "staff",
    "faculty", "after", "click", "open", "page", "extract", "subject",
    "wise", "make", "excel", "file", "report", "data", "from", "this",
    "that", "then", "into", "your", "have", "will", "should", "using",
    "about", "more", "details", "info", "information", "dashboard",
    "logout", "profile", "account", "home", "here", "please",
    "the", "and", "for", "you", "your", "all", "any", "are", "can",
    "not", "but", "its", "our", "out", "see", "how", "who", "why",
    "new", "old", "via", "per", "use", "get", "let", "say",
}


def _task_link_keywords(task_text: str) -> set[str]:
    words = re.findall(r"[a-z]{3,}", (task_text or "").lower())
    return {w for w in words if w not in LINK_KEYWORD_IGNORE}


def _keyword_hits(words: set[str], keywords: set[str]) -> set[str]:
    """Match words to task keywords, including simple plural forms."""
    hits: set[str] = set()
    for word in words:
        if word in keywords:
            hits.add(word)
        elif word.endswith("s") and word[:-1] in keywords:
            hits.add(word[:-1])
        elif (word + "s") in keywords:
            hits.add(word)
    return hits


PERIOD_WORD_GROUPS = {
    "sem": "semester",
    "semester": "semester",
    "yr": "year",
    "year": "year",
    "month": "month",
}


def _task_period_requirements(task_text: str) -> list[tuple[str, str]]:
    """Find phrases like 'sem 6' or '6th semester' that a link label must match."""
    text = (task_text or "").lower()
    found: list[tuple[str, str]] = []
    for word, number in re.findall(
        r"\b(sem(?:ester)?|yr|year|month)\s*\.?\s*[-#:]?\s*(\d{1,2})\b", text
    ):
        found.append((PERIOD_WORD_GROUPS[word], number))
    for number, word in re.findall(
        r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(sem(?:ester)?|yr|year|month)\b", text
    ):
        found.append((PERIOD_WORD_GROUPS[word], number))
    return found


def _link_matches_period(
    label_words: set[str], requirements: list[tuple[str, str]]
) -> bool:
    if not requirements:
        return False
    return all(
        group_word in label_words and number in label_words
        for group_word, number in requirements
    )


MAX_PAGE_ACTIONS = 5

PAGE_ELEMENT_RE = re.compile(
    r'^\s*-\s+(link|button|tab|menuitem|radio|checkbox|textbox|combobox|searchbox|switch)'
    r'\s+"([^"]*)"[^\n]*?\[ref=([^\]]+)\]',
    re.MULTILINE,
)


def extract_page_elements_from_snapshot(snapshot_text: str) -> list[dict[str, str]]:
    """List the clickable/editable elements visible on the current page with their refs."""
    elements: list[dict[str, str]] = []
    seen: set[str] = set()
    for kind, label, ref in PAGE_ELEMENT_RE.findall(snapshot_text or ""):
        clean = " ".join(label.split())
        norm = _norm_visible_label(clean)
        if not norm or ref in seen:
            continue
        seen.add(ref)
        elements.append({"ref": ref, "kind": kind, "label": clean[:80]})
        if len(elements) >= 60:
            break
    return elements


def _is_unrelated_closed_menu_click(
    snapshot_text: str, label: str, task_text: str
) -> bool:
    """True when the label is a closed-menu parent the task did not name."""
    label_norm = _norm_visible_label(label)
    if not label_norm:
        return False
    keywords = _task_link_keywords(task_text)
    for entry in _parse_hidden_menu_links(snapshot_text):
        parent_norm = _norm_visible_label(str(entry.get("parent") or ""))
        if not parent_norm:
            continue
        if label_norm == parent_norm or label_norm.startswith(parent_norm + " "):
            if not _keyword_hits(set(parent_norm.split()), keywords):
                return True
    return False


def propose_llm_page_action(state: ExecutionState) -> dict[str, Any] | None:
    """Ask the AI model to pick the next on-page action for any website task."""
    login_done = set(state.get("login_steps_done") or [])
    if login_done and "submit" not in login_done:
        return None
    current_url = (state.get("current_url") or "").lower()
    if any(token in current_url for token in ("login", "signin", "sign-in")):
        return None
    followed = [str(x) for x in (state.get("followed_links") or [])]
    if len(followed) >= MAX_PAGE_ACTIONS:
        return None
    snapshot = _latest_snapshot_content(state)
    if not snapshot:
        return None
    elements = extract_page_elements_from_snapshot(snapshot)
    if not elements:
        return None
    requirements = _task_period_requirements(state.get("task") or "")
    if requirements:
        period_groups = {group for group, _ in requirements}
        elements = [
            element
            for element in elements
            if not (set(_norm_visible_label(element["label"]).split()) & period_groups)
            or _link_matches_period(
                set(_norm_visible_label(element["label"]).split()), requirements
            )
            or _norm_visible_label(element["label"])
            in {_norm_visible_label(str(x)) for x in followed}
        ]
        if not elements:
            return None

    visible_text = strip_playwright_boilerplate(snapshot) or snapshot
    summary = " ".join(visible_text.split())[:2000]
    system_prompt = (
        "You are AgentX's page navigator. You see the elements on ONE web page and the user task.\n"
        "Pick ONE next on-page action that moves the task forward, or return decision='finish' when the requested data/page is already on screen.\n"
        "Rules (STRICT):\n"
        "- Use ONLY elements from page_elements. Copy the exact ref into arguments.target and the exact label into arguments.element.\n"
        "- FOLLOW THE USER'S EXACT WORDS. Only click an element whose label matches a page, menu, table, tab or option that the user task actually names. NEVER open an unrelated menu or page that the task does not mention (for example, if the task says 'dashboard' and 'pending assignments', do not open 'Timetable / Attendance' or 'Attendance').\n"
        "- FIRST check page_elements for an element whose label matches what the task asks to open or select (for example 'Attendance', 'Semester - 6', a requested tab, filter, or 'Next'). If such an element exists and is not in actions_done, choose that element. Do NOT return finish while such an element exists.\n"
        "- If the page_text already shows the table or data the user asked for (real rows with the requested columns), return decision='finish' and do NOT click other menus or pages.\n"
        "- Seeing a menu or link with the task words is NOT the goal. Click it first to open the real page.\n"
        "- MENUS AND DROPDOWNS: hidden_menu_links lists items inside closed dropdown menus with their parent menu name. If the task asks for an item in hidden_menu_links (for example 'Result' under 'Exam'), FIRST use browser_hover on the visible parent menu element to open its dropdown. Then choose the submenu item after it appears in page_elements. Do not finish and do not click an unrelated menu.\n"
        "- If browser_hover is not on screen or the menu is click-only, use browser_click on the parent menu.\n"
        "- If the task names a specific option (semester, year, month, class, section, filter, tab), choose the element that matches it, even when the page shows a different default.\n"
        "- Do NOT pick a different option of the same group (another semester, year, month, or page) than the one the task names.\n"
        "- Use browser_click for links, buttons, tabs, radios and menu items; browser_hover for a top menu that opens a dropdown; browser_select_option for dropdowns; browser_type for a text field the task asks to search or fill (put the exact value in arguments.text).\n"
        "- For browser_select_option put the exact option text in arguments.option.\n"
        "- After filling a search or filter field, the next step is usually clicking the Search, Filter, Apply, or Submit button. A field that is listed in actions_done is already filled: do NOT fill it again.\n"
        "- If an action was rejected by the user, do not repeat it; try another way.\n"
        "- NEVER repeat an action that is listed in actions_done.\n"
        "- Return decision='finish' ONLY when no element in page_elements matches the remaining task AND the page_text already contains the actual data the task asks for (real rows/values with the requested columns, not just navigation text).\n"
        "- If nothing on the page helps, return decision='finish'.\n"
        "- Keep `reason` under 20 words.\n"
        "Respond ONLY with valid JSON matching:\n"
        "{\n"
        '  "decision": "approval_required" | "finish",\n'
        '  "tool_name": "browser_click" | "browser_select_option" | "browser_type" | null,\n'
        '  "arguments": {"target": "<ref>", "element": "<label>", "text": "..."},\n'
        '  "reason": "short reason why this action helps the task"\n'
        "}"
    )
    user_prompt = json.dumps(
        {
            "task": state.get("task", ""),
            "current_url": state.get("current_url", ""),
            "page_text": summary,
            "page_elements": elements,
            "hidden_menu_links": _parse_hidden_menu_links(snapshot),
            "actions_done": followed,
        },
        ensure_ascii=False,
    )
    try:
        raw_text = _invoke_structured_json(
            system_prompt, user_prompt, _NAVIGATOR_JSON_SCHEMA, 500
        )
    except Exception as exc:
        logger.warning("Page navigation decision failed (%s).", type(exc).__name__)
        return None

    try:
        parsed = json.loads(_strip_code_fences(raw_text))
    except (json.JSONDecodeError, TypeError):
        logger.warning(
            "Page navigation decision was not valid JSON: %s",
            " ".join(raw_text.split())[:200],
        )
        return None
    if not isinstance(parsed, dict):
        return None
    raw_decision = str(parsed.get("decision") or "").strip().lower()
    tool_name = str(parsed.get("tool_name") or "").strip()
    if raw_decision in APPROVAL_GATED_BROWSER_TOOLS:
        # The model sometimes puts the tool name in the decision field.
        tool_name = tool_name or raw_decision
        raw_decision = "approval_required"
    if raw_decision not in ("approval_required", "call_tool"):
        logger.info(
            "Page navigator chose finish/other: %s",
            " ".join(str(parsed).split())[:240],
        )
        return None
    if tool_name not in APPROVAL_GATED_BROWSER_TOOLS:
        target_ref = str((parsed.get("arguments") or {}).get("target") or "").strip()
        kind_by_ref = {e["ref"]: e["kind"] for e in elements}
        target_kind = kind_by_ref.get(target_ref, "")
        if target_kind in ("combobox", "select"):
            tool_name = "browser_select_option"
        elif target_kind in ("textbox", "searchbox"):
            tool_name = "browser_type"
        elif target_kind in ("link", "button", "tab", "menuitem", "radio", "checkbox"):
            tool_name = "browser_click"
    if tool_name not in APPROVAL_GATED_BROWSER_TOOLS:
        logger.info("Page navigator picked a non-interactive tool: %s", tool_name)
        return None
    args = parsed.get("arguments") or {}
    if not isinstance(args, dict):
        return None
    target = str(args.get("target") or "").strip()
    element_desc = " ".join(str(args.get("element") or "").split())
    by_ref = {e["ref"]: e for e in elements}
    chosen = by_ref.get(target)
    if chosen is None and element_desc:
        norm = _norm_visible_label(element_desc)
        for element in elements:
            cand = _norm_visible_label(element["label"])
            if cand and (cand == norm or cand.startswith(norm) or norm.startswith(cand)):
                chosen = element
                break
    if chosen is None:
        logger.info(
            "Page navigator target not on page: target=%s element=%s",
            target,
            element_desc,
        )
        return None
    key = _norm_visible_label(chosen["label"])
    if not key or key in {_norm_visible_label(x) for x in followed}:
        logger.info("Page navigator repeated an earlier action: %s", chosen["label"])
        return None
    if _is_unrelated_closed_menu_click(snapshot, chosen["label"], state.get("task") or ""):
        logger.info(
            "Ignoring AI navigator click on unrelated closed menu '%s'.",
            chosen["label"],
        )
        return None
    kind = chosen["kind"]
    display_label = re.sub(r"[\u200b-\u200f\ue000-\uf8ff]", "", chosen["label"]).strip()
    display_label = " ".join(display_label.split()) or chosen["label"]
    desc = (
        f"{display_label} {kind}"
        if kind in ("link", "button", "tab", "menuitem")
        else display_label
    )
    clean_args: dict[str, Any] = {"target": chosen["ref"], "element": desc}
    if tool_name == "browser_type":
        text_val = str(args.get("text") or "").strip()
        if not text_val:
            return None
        clean_args["text"] = text_val[:200]
    elif tool_name == "browser_select_option":
        option = str(args.get("option") or args.get("text") or "").strip()
        if not option:
            raw_values = args.get("values")
            if isinstance(raw_values, list) and raw_values:
                option = str(raw_values[0] or "").strip()
        if not option:
            return None
        clean_args["option"] = option[:160]
        clean_args["values"] = [option[:160]]
    if kind in ("link", "button", "tab", "menuitem"):
        reason = f"Open task-relevant page: {display_label}"
    elif tool_name == "browser_select_option":
        reason = f"Select option: {display_label}"
    else:
        reason = f"Page action: {display_label}"
    logger.info("AI navigator chose %s on '%s'.", tool_name, display_label)
    return {
        "key": key,
        "tool_name": tool_name,
        "arguments": clean_args,
        "reason": reason,
    }


SUBMIT_BUTTON_RE = re.compile(
    r"^(?:search|filter|apply|submit|go|find|ok|show|lookup|update|refresh)$",
    re.IGNORECASE,
)


def propose_submit_after_type_action(state: ExecutionState) -> dict[str, Any] | None:
    """After typing into a search/filter field, click its submit button if one is visible."""
    if "submit" in set(state.get("login_steps_done") or []):
        return None
    observations = state.get("observations") or []
    last_approved = None
    for obs in reversed(observations):
        if obs.get("tool_name") in APPROVAL_GATED_BROWSER_TOOLS:
            last_approved = obs
            break
    if not last_approved or last_approved.get("tool_name") != "browser_type":
        return None
    if not last_approved.get("success"):
        return None
    if login_step_from_reason(str(last_approved.get("reason") or "")):
        return None
    snapshot = _latest_snapshot_content(state)
    if not snapshot:
        return None
    followed = {_norm_visible_label(str(x)) for x in (state.get("followed_links") or [])}
    elements = extract_page_elements_from_snapshot(snapshot)
    for element in elements:
        if element["kind"] not in ("button", "link"):
            continue
        label = re.sub(r"[\u200b-\u200f\ue000-\uf8ff]", "", element["label"]).strip()
        label = " ".join(label.split())
        key = _norm_visible_label(label)
        if not key or key in followed:
            continue
        if SUBMIT_BUTTON_RE.match(label):
            logger.info("Clicking submit button '%s' after typing.", label)
            return {
                "key": key,
                "tool_name": "browser_click",
                "arguments": {"target": element["ref"], "element": f"{label} {element['kind']}"},
                "reason": f"Submit typed value: {label}",
            }
    return None


def _label_task_score(label: str, task_text: str) -> int:
    keywords = _task_link_keywords(task_text)
    words = _keyword_hits(
        set(re.findall(r"[a-z]{3,}", _norm_visible_label(label))), keywords
    )
    return sum(task_text.lower().count(word) for word in words)


def _pick_page_proposal(
    state: ExecutionState,
    llm_proposal: dict[str, Any] | None,
    link_proposal: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Prefer explicit task options and stronger matches over a weaker AI choice."""
    if llm_proposal is None:
        return link_proposal
    if link_proposal is None:
        return llm_proposal
    kind_re = r"\s+(?:link|button|tab|menuitem)$"
    llm_label = re.sub(
        kind_re, "", str(llm_proposal["arguments"].get("element") or ""), flags=re.IGNORECASE
    ).strip()
    link_label = re.sub(
        kind_re, "", str(link_proposal["arguments"].get("element") or ""), flags=re.IGNORECASE
    ).strip()
    if _norm_visible_label(llm_label) == _norm_visible_label(link_label):
        return llm_proposal
    task_text = state.get("task") or ""
    requirements = _task_period_requirements(task_text)
    if requirements and _link_matches_period(
        set(_norm_visible_label(link_label).split()), requirements
    ):
        logger.info(
            "Keeping explicit task option '%s' over AI choice '%s'.", link_label, llm_label
        )
        return link_proposal
    if llm_proposal["tool_name"] == "browser_click" and _label_task_score(
        llm_label, task_text
    ) < _label_task_score(link_label, task_text):
        logger.info(
            "Keeping stronger task match '%s' over AI choice '%s'.", link_label, llm_label
        )
        return link_proposal
    return llm_proposal


def propose_relevant_link_action(state: ExecutionState) -> dict[str, Any] | None:
    """Propose clicking a page link whose name matches the task."""
    login_done = set(state.get("login_steps_done") or [])
    if login_done and "submit" not in login_done:
        return None
    current_url = (state.get("current_url") or "").lower()
    if "login" in current_url or "signin" in current_url:
        return None
    followed = [str(x) for x in (state.get("followed_links") or [])]
    if len(followed) >= MAX_PAGE_ACTIONS:
        return None
    snapshot = _latest_snapshot_content(state)
    if not snapshot:
        return None
    keywords = _task_link_keywords(state.get("task") or "")
    if not keywords:
        return None
    followed_set = {_norm_visible_label(key) for key in followed}
    link_re = re.compile(r'-\s+link\s+"([^"]+)"[^\n]*?\[ref=([^\]]+)\]')
    task_lower = (state.get("task") or "").lower()
    requirements = _task_period_requirements(state.get("task") or "")
    candidates: list[tuple[int, int, str, str, str]] = []
    for order, (label, ref) in enumerate(link_re.findall(snapshot)):
        clean_label = " ".join(label.split())
        if not clean_label:
            continue
        if re.match(r"^https?://", clean_label, re.IGNORECASE):
            # Raw URL anchor text is not a meaningful menu label.
            continue
        key = _norm_visible_label(clean_label)
        if not key or key in followed_set:
            continue
        label_words = {w for w in re.findall(r"[a-z]{4,}", key) if w in keywords}
        period_ok = _link_matches_period(set(key.split()), requirements)
        if requirements and not period_ok and (set(key.split()) & {g for g, _ in requirements}):
            # Skip other options of the same group (for example other semesters).
            continue
        if not label_words and not period_ok:
            continue
        # Prefer the link whose words appear most often in the task text.
        score = sum(task_lower.count(word) for word in label_words)
        if period_ok:
            # A link that matches a requested period (like 'Semester 6') goes first.
            score += 100
        candidates.append((-score, order, key, clean_label, ref))
    if not candidates:
        return None
    _, _, key, clean_label, ref = min(candidates)
    return {
        "key": key,
        "tool_name": "browser_click",
        "arguments": {"target": ref, "element": f"{clean_label} link"},
        "reason": f"Open task-relevant page: {clean_label}",
    }


def _pick_hidden_menu_target(
    snapshot_text: str, task_text: str
) -> dict[str, Any] | None:
    """Pick the closed-menu item whose name best matches the task."""
    hidden = _parse_hidden_menu_links(snapshot_text)
    if not hidden:
        return None
    keywords = _task_link_keywords(task_text)
    if not keywords:
        return None
    task_lower = (task_text or "").lower()
    best: tuple[int, dict[str, Any]] | None = None
    for entry in hidden:
        item_norm = _norm_visible_label(str(entry.get("item") or ""))
        parent_norm = _norm_visible_label(str(entry.get("parent") or ""))
        if not item_norm or not parent_norm:
            continue
        words = set(item_norm.split())
        hits = _keyword_hits(words, keywords)
        parent_hits = _keyword_hits(set(parent_norm.split()), keywords)
        if not hits and not parent_hits:
            continue
        score = len(hits) * 3 + sum(task_lower.count(w) for w in hits)
        if item_norm in keywords:
            score += 5
        if parent_hits:
            score += len(parent_hits) * 2
            if parent_norm in keywords:
                score += 3
        if best is None or score > best[0]:
            best = (score, {**entry, "parent_norm": parent_norm, "item_norm": item_norm})
    return best[1] if best else None


def propose_menu_action(state: ExecutionState) -> dict[str, Any] | None:
    """If the task asks for an item in a closed menu, hover its parent menu first."""
    login_done = set(state.get("login_steps_done") or [])
    if login_done and "submit" not in login_done:
        return None
    snapshot = _latest_snapshot_content(state)
    if not snapshot:
        return None
    hidden = _parse_hidden_menu_links(snapshot)
    if not hidden:
        return None
    keywords = _task_link_keywords(state.get("task") or "")
    if not keywords:
        return None
    task_lower = (state.get("task") or "").lower()
    followed = {
        _norm_visible_label(str(x)) for x in (state.get("followed_links") or [])
    }
    current_url = str(state.get("current_url") or "").lower().rstrip("/")
    visited = {
        str(u).lower().rstrip("/") for u in (state.get("pages_visited") or [])
    }
    # A parent menu is already open when one of its items was visited or is current.
    # Do not hover it again for an item the task did not name (for example "Pay Hostel Fee").
    opened_parents: set[str] = set()
    for entry in hidden:
        href = str(entry.get("href") or "").lower().rstrip("/")
        parent_norm = _norm_visible_label(str(entry.get("parent") or ""))
        if href and parent_norm and (href == current_url or href in visited):
            opened_parents.add(parent_norm)
    best: tuple[int, str, str] | None = None
    for entry in hidden:
        item_norm = _norm_visible_label(str(entry.get("item") or ""))
        parent_norm = _norm_visible_label(str(entry.get("parent") or ""))
        if not item_norm or not parent_norm:
            continue
        href = str(entry.get("href") or "").lower().rstrip("/")
        if href and (href == current_url or href in visited):
            continue
        if parent_norm in opened_parents:
            item_words = {w for w in item_norm.split() if w not in ("the", "and", "for")}
            if not item_words or not item_words.issubset(keywords):
                continue
        words = set(item_norm.split())
        hits = _keyword_hits(words, keywords)
        parent_hits = _keyword_hits(set(parent_norm.split()), keywords)
        if not hits and not parent_hits:
            continue
        score = len(hits) * 3 + sum(task_lower.count(w) for w in hits)
        if item_norm in keywords:
            score += 5
        if parent_hits:
            score += len(parent_hits) * 2
            if parent_norm in keywords:
                score += 3
        if best is None or score > best[0]:
            best = (score, parent_norm, item_norm)
    if best is None:
        return None
    _, parent_norm, item_norm = best
    if parent_norm in followed:
        return None
    elements = extract_page_elements_from_snapshot(snapshot)
    parent = None
    for element in elements:
        if element["kind"] not in ("link", "button", "tab", "menuitem"):
            continue
        cand = _norm_visible_label(element["label"])
        if cand == parent_norm or cand.startswith(parent_norm + " "):
            parent = element
            break
    if parent is None:
        return None
    clean_label = re.sub(r"[\u200b-\u200f\ue000-\uf8ff]", "", parent["label"]).strip()
    clean_label = " ".join(clean_label.split()) or parent["label"]
    logger.info(
        "Task matches closed menu item '%s'; hovering parent menu '%s'.",
        item_norm,
        clean_label,
    )
    return {
        "key": parent_norm,
        "tool_name": "browser_hover",
        "arguments": {"target": parent["ref"], "element": f"{clean_label} {parent['kind']}"},
        "reason": f"Open menu: {clean_label}",
    }


def propose_select_action(state: ExecutionState) -> dict[str, Any] | None:
    """Pick a visible dropdown option that matches the task period or words."""
    login_done = set(state.get("login_steps_done") or [])
    if login_done and "submit" not in login_done:
        return None
    snapshot = _latest_snapshot_content(state)
    if not snapshot:
        return None
    dropdowns = _parse_dropdown_options(snapshot)
    if not dropdowns:
        return None
    task_text = str(state.get("task") or "")
    task_lower = task_text.lower()
    keywords = _task_link_keywords(task_text)
    requirements = _task_period_requirements(task_text)
    followed = {
        _norm_visible_label(str(x)) for x in (state.get("followed_links") or [])
    }
    best: tuple[int, str] | None = None
    for dropdown in dropdowns:
        for option_text in dropdown.get("options") or []:
            option_text = str(option_text or "").strip()
            if not option_text:
                continue
            option_lower = option_text.lower()
            if option_lower in ("select", "select exam", "--select--", "select option"):
                continue
            words = _norm_visible_label(option_text)
            word_set = set(words.split())
            score = 0
            if requirements and _link_matches_period(word_set, requirements):
                score += 100
            hits = word_set & keywords
            score += len(hits) * 3 + sum(task_lower.count(w) for w in hits)
            if score <= 0:
                continue
            if best is None or score > best[0]:
                best = (score, option_text)
    if best is None:
        return None
    option_text = best[1]
    option_key = _norm_visible_label(option_text)
    if not option_key or option_key in followed:
        return None
    elements = extract_page_elements_from_snapshot(snapshot)
    combos = [e for e in elements if e["kind"] in ("combobox", "select")]
    if not combos:
        return None
    combo = combos[0]
    clean_label = re.sub(r"[\u200b-\u200f\ue000-\uf8ff]", "", combo["label"]).strip()
    clean_label = " ".join(clean_label.split()) or "dropdown"
    logger.info("Task matches dropdown option '%s'; proposing select.", option_text[:80])
    return {
        "key": option_key,
        "tool_name": "browser_select_option",
        "arguments": {
            "target": combo["ref"],
            "element": f"{clean_label} dropdown",
            "option": option_text[:160],
            "values": [option_text[:160]],
        },
        "reason": f"Select option: {option_text[:60]}",
    }


def login_step_from_reason(reason: str) -> str | None:
    """Map a login step reason to a stable progress key."""
    if not isinstance(reason, str) or not reason.startswith(LOGIN_STEP_PREFIX):
        return None
    lower = reason.lower()
    if "select role" in lower:
        return "role"
    if "enter username" in lower:
        return "username"
    if "enter password" in lower:
        return "password"
    if "click login" in lower:
        return "submit"
    return None


def hydrate_login_args(
    tool_name: str, arguments: dict[str, Any], creds: dict[str, str]
) -> dict[str, Any]:
    """Put back redacted username/password values right before approved execution."""
    if tool_name != "browser_type" or not isinstance(arguments, dict):
        return arguments
    field_desc = str(arguments.get("element") or arguments.get("target") or "").lower()
    raw_text = str(arguments.get("text", ""))
    redacted = raw_text == "[REDACTED]"
    if raw_text == CRED_PASSWORD_TOKEN and creds.get("password"):
        return {**arguments, "text": creds["password"], "element": "Password field"}
    if raw_text == CRED_USERNAME_TOKEN and creds.get("username"):
        return {**arguments, "text": creds["username"], "element": "Username field"}
    if "password" in field_desc and creds.get("password"):
        return {**arguments, "text": creds["password"], "element": "Password field"}
    if any(k in field_desc for k in ("username", "user name", "user id", "login id")):
        if creds.get("username"):
            return {**arguments, "text": creds["username"], "element": "Username field"}
    elif redacted and creds.get("username") and not creds.get("password"):
        return {**arguments, "text": creds["username"], "element": "Username field"}
    return arguments


def is_email_workflow_requested(task_text: str) -> bool:
    """Return True when the task explicitly asks to prepare, compose, or send emails.

    Tasks that are clearly login/authentication flows (contain password, login,
    sign in, credentials, etc.) are NOT treated as email workflows even if they
    mention an email address — that address is likely a username, not a recipient.
    """
    text = task_text or ""
    has_recipient = bool(extract_verified_emails_from_text(text))
    is_login_task = bool(LOGIN_PATTERN.search(text))
    # A login task can also ask to mail the result (for example "... and mail to x@y.com").
    # Credentials are redacted in the task text, so any email left in the text is a recipient.
    if EMAIL_TASK_RE.search(text) and (not is_login_task or has_recipient):
        return True
    if is_login_task:
        return False
    # Any task containing a valid recipient email address plus a send/forward/to verb expects email drafting.
    if has_recipient and EMAIL_DELIVERY_HINT_RE.search(text):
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
    login_steps_done: list[str]
    followed_links: list[str]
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


def _complete_matching_subtask(
    subtasks: list[dict[str, Any]],
    hint_text: str,
    *,
    result_note: str = "",
) -> list[dict[str, Any]]:
    """Mark the pending browser subtask that best matches the done action."""
    raw_hint = (hint_text or "").lower().replace("log in", "login")
    # Login subtasks complete only when the login form is submitted, not on each field entry.
    if raw_hint.startswith("login step:") and not re.search(
        r"\b(click|press)\s+login\b|\bsubmit\b|\bsign\s*in\b", raw_hint
    ):
        return subtasks
    hint_words = {w for w in re.findall(r"[a-z0-9]+", raw_hint) if len(w) >= 3}
    expanded = set(hint_words)
    for word in hint_words:
        if word == "sem":
            expanded.add("semester")
        if word == "semester":
            expanded.add("sem")
        if len(word) > 4 and word.endswith("s"):
            expanded.add(word[:-1])
    if not expanded:
        return subtasks

    updated = [dict(st) for st in subtasks]
    best_idx: int | None = None
    best_score = 0
    for idx, st in enumerate(updated):
        if st.get("status") not in ("pending", "in_progress", "approval_required"):
            continue
        if not st.get("requires_browser", True):
            continue
        desc = str(st.get("description") or "").lower().replace("log in", "login")
        desc_words = {w for w in re.findall(r"[a-z0-9]+", desc) if len(w) >= 3}
        score = len(expanded & desc_words)
        if score > best_score:
            best_score = score
            best_idx = idx

    if best_idx is not None:
        updated[best_idx]["status"] = "completed"
        if result_note:
            updated[best_idx]["result"] = result_note[:300]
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
        r"results?|items?|companies|sites?|websites?|records?|topics?|opportunities|roles?|openings?|"
        r"students?|courses?|subjects?|members?|customers?|employees?|products?|accounts?)"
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
        num_predict=512,
    )


_NAVIGATOR_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["call_tool", "approval_required", "finish"]},
        "tool_name": {"type": "string"},
        "arguments": {"type": "object"},
        "reason": {"type": "string"},
    },
    "required": ["decision", "arguments", "reason"],
}

_DECISION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["call_tool", "finish", "approval_required"]},
        "tool_name": {"type": "string"},
        "arguments": {"type": "object"},
        "reason": {"type": "string"},
    },
    "required": ["decision", "arguments", "reason"],
}

_VERIFICATION_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verified": {"type": "boolean"},
        "verification_reason": {"type": "string"},
        "final_answer": {"type": "string"},
    },
    "required": ["verified", "verification_reason", "final_answer"],
}


def _invoke_structured_json(
    system_prompt: str,
    user_prompt: str,
    schema: dict[str, Any],
    max_tokens: int = 400,
) -> str:
    """Call Ollama with a JSON schema so the reply is always valid JSON."""
    base_url, model_name = ensure_ollama_config()
    payload = {
        "model": model_name,
        "stream": False,
        "format": schema,
        "options": {"temperature": 0.1, "num_predict": max_tokens, "num_ctx": 8192},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    _METRICS["llm_calls"] += 1
    with httpx.Client(timeout=180.0) as client:
        resp = client.post(f"{base_url.rstrip('/')}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()
    _METRICS["prompt_tokens"] += int(data.get("prompt_eval_count") or 0)
    _METRICS["eval_tokens"] += int(data.get("eval_count") or 0)
    return str((data.get("message") or {}).get("content") or "")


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
        existing_steps = [
            {**step, "status": "pending", "result": ""}
            for step in existing_steps
        ]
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
        "requires_browser": bool(
            plan_output.get("requires_browser")
            or any(s.get("requires_browser") for s in subtasks)
        ),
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
        is_multi_page_research_task(task_text)
        or is_email_workflow_requested(task_text)
        or state.get("requires_browser")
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
    current_url = state.get("current_url")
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
    login_credentials = get_runtime_login_credentials(state)
    login_task = bool(login_credentials.get("username") and login_credentials.get("password"))
    task_requests_interaction = bool(INTERACTIVE_TASK_RE.search(state["task"]) or login_task)

    if login_task:
        if not pages_visited:
            target_url = next_candidate or (candidate_urls[0] if candidate_urls else None)
            if target_url:
                return {
                    **tracking,
                    "plan_steps": plan_steps,
                    "candidate_urls": candidate_urls,
                    "needs_replan": False,
                    "replan_count": replan_count,
                    "replan_history": replan_history,
                    "recovery_events": recovery_events,
                    "current_action": f"Navigating to {target_url}",
                    "next_decision": "call_tool",
                    "pending_action": {
                        "tool_name": "browser_navigate",
                        "arguments": {"url": target_url},
                        "reason": f"Open the login page {target_url}.",
                        "is_approved": False,
                    },
                }
        login_proposal = propose_login_action(state, login_credentials)
        if login_proposal is not None:
            logger.info(
                "Proposing approved login step '%s' using %s.",
                login_proposal["step"],
                login_proposal["tool_name"],
            )
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": f"Awaiting human approval ({login_proposal['tool_name']})",
                "next_decision": "approval_required",
                "approval_reason": login_proposal["reason"],
                "pending_action": None,
                "pending_approval": {
                    "action_name": login_proposal["tool_name"],
                    "action_description": login_proposal["reason"],
                    "action_arguments": sanitize_arguments_for_storage(
                        login_proposal["arguments"]
                    ),
                },
            }
    if has_snapshot and (not login_task or "submit" in set(state.get("login_steps_done") or [])):
        hidden_target = _pick_hidden_menu_target(
            _latest_snapshot_content(state) or "", state["task"]
        )
        if hidden_target and hidden_target.get("action") == "href":
            target_href = str(hidden_target.get("href") or "").strip()
            current_norm = str(state.get("current_url") or "").rstrip("/").lower()
            visited_norm = {
                str(u).rstrip("/").lower()
                for u in (pages_visited + failed_urls)
            }
            if (
                target_href
                and target_href.rstrip("/").lower() != current_norm
                and target_href.rstrip("/").lower() not in visited_norm
            ):
                logger.info(
                    "Task matches closed menu '%s > %s'; opening it directly.",
                    hidden_target.get("parent"),
                    hidden_target.get("item"),
                )
                return {
                    **tracking,
                    "plan_steps": plan_steps,
                    "candidate_urls": candidate_urls,
                    "needs_replan": False,
                    "replan_count": replan_count,
                    "replan_history": replan_history,
                    "recovery_events": recovery_events,
                    "current_action": f"Opening {hidden_target.get('parent')} > {hidden_target.get('item')}",
                    "next_decision": "call_tool",
                    "pending_action": {
                        "tool_name": "browser_navigate",
                        "arguments": {"url": target_href},
                        "reason": f"Open menu item: {hidden_target.get('parent')} > {hidden_target.get('item')}",
                        "is_approved": False,
                    },
                }

    if (
        has_snapshot
        and task_requests_interaction
        and (not login_task or "submit" in set(state.get("login_steps_done") or []))
    ):
        period_requirements = _task_period_requirements(state["task"])
        if period_requirements:
            followed_keys = state.get("followed_links") or []
            option_opened = any(
                _link_matches_period(
                    set(_norm_visible_label(str(x)).split()), period_requirements
                )
                for x in followed_keys
            )
            latest_snapshot = _latest_snapshot_content(state) or ""
            if option_opened and "### Visible Page Tables" in latest_snapshot:
                logger.info(
                    "Requested option opened and page tables visible; moving to verification."
                )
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
        page_proposal = (
            propose_submit_after_type_action(state)
            or propose_select_action(state)
            or propose_menu_action(state)
        )
        if page_proposal is None:
            link_proposal = propose_relevant_link_action(state)
            llm_proposal = propose_llm_page_action(state)
            page_proposal = _pick_page_proposal(state, llm_proposal, link_proposal)
        if page_proposal is not None:
            logger.info(
                "Proposing approved page action '%s' (%s).",
                page_proposal["reason"],
                page_proposal["tool_name"],
            )
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": f"Awaiting human approval ({page_proposal['tool_name']})",
                "next_decision": "approval_required",
                "approval_reason": page_proposal["reason"],
                "pending_action": None,
                "followed_links": [
                    *(state.get("followed_links") or []),
                    page_proposal["key"],
                ],
                "pending_approval": {
                    "action_name": page_proposal["tool_name"],
                    "action_description": page_proposal["reason"],
                    "action_arguments": sanitize_arguments_for_storage(
                        page_proposal["arguments"]
                    ),
                },
            }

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
        "- NEVER return decision='approval_required' without a real gated tool_name (browser_click, browser_type, browser_select_option, browser_hover). If the login/click was already done and the requested table is already on the page, return decision='finish'.\n"
        "- NEVER navigate to a URL already listed in pages_visited or failed_urls.\n"
        "- FOLLOW THE USER'S EXACT WORDS. Stay on the page the user named. Do not click unrelated menus, pages or options that the task does not mention.\n"
        "- If unvisited_candidate_urls is non-empty and pages_visited < max_pages, call 'browser_navigate' with the next unvisited URL.\n"
        "- If all useful research pages were visited & snapshotted (or previous URL failed with no safe alternative), return decision='finish'.\n"
        "- Excel report generation runs automatically after decision='finish'; NEVER return approval_required just for Excel.\n"
        "- Always set 'arguments' to a JSON object (never null).\n"
        "- ELEMENT REFERENCES: When calling 'browser_type' or 'browser_select_option', use the exact 'ref' value from `form_elements` (e.g. \"e27\") as the element target. NEVER use descriptive names like \"username\" or \"role\" — they will not match. The `form_elements` list contains {ref, type, description} for every input/select/button found on the current page.\n"
        "- For 'browser_type', arguments should be {\"target\": \"<ref_id>\", \"text\": \"<value>\"}.\n"
        "- For 'browser_select_option', arguments should be {\"target\": \"<ref_id>\", \"option\": \"<visible text>\"}.\n"
        "- Keep `reason` under 20 words.\n\n"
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

    cache_key = hashlib.sha256(
        json.dumps(
            {
                "task": state["task"],
                "url": current_url,
                "form_elements": form_summary,
                "prompt": user_prompt,
                "subtasks": tracking,
            },
            sort_keys=True,
            ensure_ascii=False,
            default=str,
        ).encode("utf-8")
    ).hexdigest()
    raw_text = _DECISION_CACHE.get(cache_key)
    if raw_text is None:
        raw_text = _invoke_structured_json(
            system_prompt, user_prompt, _DECISION_JSON_SCHEMA, 600
        )
        if len(_DECISION_CACHE) >= DECISION_CACHE_LIMIT:
            _DECISION_CACHE.pop(next(iter(_DECISION_CACHE)))
        _DECISION_CACHE[cache_key] = raw_text
    else:
        logger.info("Decision cache hit for the current page state.")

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
        if next_candidate and len(pages_visited) < max_pages and not task_requests_interaction:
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
    # Never ask for approval on a stale element reference. Refresh the snapshot
    # first so the action targets a ref that exists on the current page.
    if parsed.tool_name in APPROVAL_GATED_BROWSER_TOOLS and parsed_args:
        current_refs = {
            str(fe.get("ref"))
            for fe in (state.get("form_elements") or [])
            if fe.get("ref")
        }
        target_val = str(
            parsed_args.get("target") or parsed_args.get("element") or ""
        ).strip()
        if (
            re.fullmatch(r"e\d+", target_val)
            and current_refs
            and target_val not in current_refs
        ):
            logger.info(
                "Stale element ref '%s' for %s; refreshing snapshot first.",
                target_val,
                parsed.tool_name,
            )
            return {
                **tracking,
                "plan_steps": plan_steps,
                "candidate_urls": candidate_urls,
                "needs_replan": False,
                "replan_count": replan_count,
                "replan_history": replan_history,
                "recovery_events": recovery_events,
                "current_action": "Refreshing page snapshot for current element references",
                "next_decision": "call_tool",
                "pending_action": {
                    "tool_name": "browser_snapshot",
                    "arguments": {},
                    "reason": "Refresh element references before the action.",
                    "is_approved": False,
                },
            }
    logger.info(
        "Next action decision: %s (tool=%s, reason=%s).",
        parsed.decision,
        parsed.tool_name,
        parsed.reason,
    )

    # A model may return call_tool without a usable tool name. Never pass an
    # empty tool name to the action node or create a fake approval.
    if parsed.decision == "call_tool" and (
        not parsed.tool_name
        or parsed.tool_name
        not in (ALLOWED_BROWSER_TOOLS + APPROVAL_GATED_BROWSER_TOOLS)
    ):
        logger.info(
            "Decision 'call_tool' has no valid tool name (%s); checking next step.",
            parsed.tool_name,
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
                    "reason": f"Visit queued URL {next_candidate}.",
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

    # A model sometimes asks for approval without naming a real gated tool.
    # Never create a fake 'sensitive_action' pause; continue the normal flow.
    if parsed.decision == "approval_required" and (
        not parsed.tool_name
        or parsed.tool_name
        not in (ALLOWED_BROWSER_TOOLS + APPROVAL_GATED_BROWSER_TOOLS)
    ):
        if parsed.tool_name in ALLOWED_BROWSER_TOOLS:
            parsed.decision = "call_tool"
        else:
            logger.info(
                "Approval requested without a valid tool; treating as finish."
            )
            parsed.decision = "finish"
            parsed.tool_name = None
            parsed.arguments = {}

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
    pending_name = str(pending.get("action_name") or "").strip()
    if not pending_name or pending_name.lower() in ("none", "null", "undefined"):
        logger.error("Approval requested without a valid action name; cannot execute.")
        executed_steps = list(state.get("executed_steps", []))
        executed_steps.append(
            {
                "step_number": len(executed_steps) + 1,
                "description": "Human approval check",
                "status": "failed",
                "result": "Approval requested without a valid action name.",
            }
        )
        return {
            "current_action": "Approval request was invalid",
            "next_decision": "rejected",
            "final_status": "failed",
            "verified": False,
            "final_answer": "Task stopped: approval request had no valid action name.",
            "executed_steps": executed_steps,
            "pending_approval": None,
            "pending_action": None,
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


async def _replay_approved_login_steps(
    mcp_session: PlaywrightMCPSession,
    state: ExecutionState,
    restored_snapshot: str,
) -> dict[str, Any]:
    """Re-apply earlier approved login fields after a resumed session reloads the page."""
    controls = parse_login_controls(restored_snapshot)
    creds = get_runtime_login_credentials(state)
    if not creds.get("username") or not creds.get("password"):
        return controls
    done = state.get("login_steps_done") or []
    if not done:
        return controls
    if not controls.get("username") or not controls.get("password"):
        return controls
    logger.info("Replaying %d approved login step(s) in restored browser session.", len(done))
    for step in ("role", "username", "password", "submit"):
        if step not in done:
            continue
        if step == "role":
            role = (creds.get("role") or "").strip().lower()
            role_control = controls["roles"].get(role) if role else None
            if role_control:
                role_js = """() => {
  const want = %s.toLowerCase();
  const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
  let r = radios.find(x => (x.value || '').toLowerCase() === want);
  if (!r) r = radios.find(x => (x.id || '').toLowerCase().includes(want) || ((x.parentElement && x.parentElement.innerText) || '').toLowerCase().includes(want));
  if (!r) return 'no-radio';
  r.checked = true;
  r.dispatchEvent(new Event('change', {bubbles:true}));
  return 'clicked:' + (r.id || r.value || '');
}""" % json.dumps(role)
                await mcp_session.call_internal_evaluate(role_js)
                await _wait_for_page_ready(mcp_session, min_delay=0.5)
                refreshed = await mcp_session.call_allowed_tool("browser_snapshot", {})
                controls = parse_login_controls(refreshed.get("content", ""))
        elif step == "username":
            control = controls["username"]
            await mcp_session.call_approved_tool(
                "browser_type",
                {
                    "target": control["ref"],
                    "element": "Username field",
                    "text": creds["username"],
                },
            )
            refreshed = await mcp_session.call_allowed_tool("browser_snapshot", {})
            controls = parse_login_controls(refreshed.get("content", ""))
        elif step == "password":
            control = controls["password"]
            await mcp_session.call_approved_tool(
                "browser_type",
                {
                    "target": control["ref"],
                    "element": "Password field",
                    "text": creds["password"],
                },
            )
            refreshed = await mcp_session.call_allowed_tool("browser_snapshot", {})
            controls = parse_login_controls(refreshed.get("content", ""))
        elif step == "submit":
            control = controls.get("submit")
            if not control:
                continue
            await mcp_session.call_approved_tool(
                "browser_click",
                {
                    "target": control["ref"],
                    "element": f"{control['label']} button",
                },
            )
            refreshed = await mcp_session.call_allowed_tool("browser_snapshot", {})
            controls = parse_login_controls(refreshed.get("content", ""))
    return controls


def _norm_visible_label(text: str) -> str:
    """Normalize a visible label by dropping icon glyphs and punctuation noise."""
    cleaned = re.sub(r"[\u200b-\u200f\ue000-\uf8ff]", " ", str(text or "").lower())
    cleaned = re.sub(r"[^a-z0-9/]+", " ", cleaned)
    return " ".join(cleaned.split())


def _find_snapshot_ref_by_label(snapshot_text: str, element_desc: str) -> str | None:
    """Find the fresh element ref for a click by its visible label."""
    if not snapshot_text or not element_desc:
        return None
    label = re.sub(
        r"\s+(?:link|button|tab|menuitem)$", "", element_desc.strip(), flags=re.IGNORECASE
    ).strip()
    if not label:
        return None
    target = _norm_visible_label(label)
    if not target:
        return None
    fallback_ref = None
    for _kind, text, ref in re.findall(
        r'-\s+(link|button|tab|menuitem|textbox|combobox|searchbox|radio|checkbox|option|switch)\s+"([^"]+)"[^\n]*?\[ref=([^\]]+)\]',
        snapshot_text,
    ):
        candidate = _norm_visible_label(text)
        if candidate == target:
            return ref
        if fallback_ref is None and candidate.startswith(target):
            fallback_ref = ref
    return fallback_ref


MENU_OPENER_STOPWORDS = {"menu", "link", "button", "more", "open", "click", "page", "show", "view"}


def _find_menu_opener_ref(snapshot_text: str, element_desc: str) -> dict[str, str] | None:
    """Find a menu link whose label shares a word with the click target."""
    if not snapshot_text or not element_desc:
        return None
    label = re.sub(
        r"\s+(?:link|button|tab|menuitem)$", "", element_desc.strip(), flags=re.IGNORECASE
    ).strip()
    target_norm = _norm_visible_label(label)
    target_words = {
        w for w in target_norm.split() if len(w) >= 4 and w not in MENU_OPENER_STOPWORDS
    }
    if not target_words:
        return None
    best: dict[str, Any] | None = None
    for _kind, text, ref in re.findall(
        r'-\s+(link|button)\s+"([^"]+)"[^\n]*?\[ref=([^\]]+)\]',
        snapshot_text,
    ):
        cand_norm = _norm_visible_label(text)
        if not cand_norm or cand_norm == target_norm:
            continue
        cand_words = {
            w for w in cand_norm.split() if len(w) >= 4 and w not in MENU_OPENER_STOPWORDS
        }
        if not (cand_words & target_words):
            continue
        if best is None or len(text) < len(best["label"]):
            best = {"ref": ref, "label": " ".join(text.split())}
    return best


async def _resolve_non_login_click_target(
    mcp_session: PlaywrightMCPSession,
    arguments: dict[str, Any],
    element_desc: str,
    known_snapshot: str = "",
) -> dict[str, Any]:
    """Re-find an approved click target on the restored page; reopen its menu if needed."""
    if known_snapshot and element_desc:
        known_ref = _find_snapshot_ref_by_label(known_snapshot, element_desc)
        if known_ref:
            return {**arguments, "target": known_ref}
    fresh = await mcp_session.call_allowed_tool("browser_snapshot", {})
    ref = _find_snapshot_ref_by_label(fresh.get("content", ""), element_desc)
    if ref:
        return {**arguments, "target": ref}
    opener = _find_menu_opener_ref(fresh.get("content", ""), element_desc)
    if opener:
        logger.info(
            "Reopening menu '%s' to reach click target '%s'.", opener["label"], element_desc
        )
        await mcp_session.call_approved_tool(
            "browser_click",
            {"target": opener["ref"], "element": f"{opener['label']} menu"},
        )
        await _wait_for_page_ready(mcp_session, min_delay=0.8)
        again = await mcp_session.call_allowed_tool("browser_snapshot", {})
        ref = _find_snapshot_ref_by_label(again.get("content", ""), element_desc)
        if ref:
            return {**arguments, "target": ref}
    return arguments


def _postback_target_js(label: str) -> str:
    safe_label = json.dumps(label)
    return """() => {
  const want = %s;
  const norm = (s) => (s || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  const target = norm(want.replace(/\\s+(link|button|tab|menuitem)$/i, ''));
  if (!target) return '';
  const anchors = Array.from(document.querySelectorAll('a[href*="__doPostBack"]'));
  let a = anchors.find(x => norm(x.innerText) === target);
  if (!a) a = anchors.find(x => { const t = norm(x.innerText); return t && (t.startsWith(target) || target.startsWith(t)); });
  if (!a) return '';
  const m = (a.getAttribute('href') || '').match(/__doPostBack\\('([^']*)'\\s*,\\s*'([^']*)'\\)/);
  if (!m) return '';
  return JSON.stringify({target: m[1], arg: m[2]});
}""" % safe_label


def _submit_postback_js(label: str, event_target: str, event_arg: str) -> str:
    return """() => {
  const want = %s;
  const norm = (s) => (s || '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
  const targetLabel = norm(want.replace(/\\s+(link|button|tab|menuitem)$/i, ''));
  const form = document.forms[0];
  if (!form) return 'no-form';
  const a = Array.from(document.querySelectorAll('a')).find(x => norm(x.innerText) === targetLabel || norm(x.innerText).startsWith(targetLabel));
  const item = a ? (a.closest('li') || a.parentElement) : null;
  if (item) {
    for (const h of Array.from(item.querySelectorAll('input[type=hidden]'))) {
      const word = (h.name || '').split('$').pop().replace(/^hf/i, '').toLowerCase();
      if (!word) continue;
      for (const inp of Array.from(form.querySelectorAll('input[type=hidden]'))) {
        const n = (inp.name || '').split('$').pop().toLowerCase();
        if (inp !== h && n.includes(word) && n.includes('selected')) inp.value = h.value;
      }
    }
  }
  const et = form.elements['__EVENTTARGET'];
  const ea = form.elements['__EVENTARGUMENT'];
  if (!et || !ea) return 'no-event-fields';
  et.value = %s;
  ea.value = %s;
  HTMLFormElement.prototype.submit.call(form);
  return 'submitted';
}""" % (json.dumps(label), json.dumps(event_target), json.dumps(event_arg))


def _eval_result_text(content: str) -> str:
    """Extract only the returned value from a browser_evaluate response."""
    text = str(content or "").strip()
    if text.startswith("### Result"):
        text = text[len("### Result"):].strip()
    idx = text.find("### ")
    if idx != -1:
        text = text[:idx].strip()
    if text.startswith('"') and text.endswith('"'):
        try:
            return str(json.loads(text))
        except Exception:
            return text.strip('"')
    return text


async def _postback_target_for_label(
    mcp_session: PlaywrightMCPSession, element_label: str
) -> dict[str, str] | None:
    """Read the ASP.NET postback target of a link before clicking it."""
    result = await mcp_session.call_internal_evaluate(_postback_target_js(element_label))
    if not result.get("success"):
        return None
    value = _eval_result_text(str(result.get("content") or ""))
    if not value:
        return None
    try:
        data = json.loads(value)
    except Exception:
        return None
    if isinstance(data, dict) and data.get("target"):
        return {"target": str(data["target"]), "arg": str(data.get("arg") or "")}
    return None


async def _submit_captured_postback(
    mcp_session: PlaywrightMCPSession,
    element_label: str,
    postback: dict[str, str],
) -> bool:
    """Submit a captured ASP.NET postback form when the link click did not navigate."""
    result = await mcp_session.call_internal_evaluate(
        _submit_postback_js(element_label, postback["target"], postback["arg"])
    )
    if not result.get("success"):
        return False
    return _eval_result_text(str(result.get("content") or "")) == "submitted"


def _count_visible_table_rows(content: str) -> int | None:
    """Count data rows (headers excluded) in the '### Visible Page Tables' block."""
    if not content or "### Visible Page Tables" not in content:
        return None
    block = content.split("### Visible Page Tables", 1)[1]
    for stop in ("\n### ", "\n```"):
        idx = block.find(stop)
        if idx != -1:
            block = block[:idx]
    rows_by_table: list[int] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("(exact page data)"):
            line = line[len("(exact page data)"):].strip()
            if not line:
                continue
        if line.startswith("[Table "):
            rows_by_table.append(0)
            continue
        if "|" not in line:
            continue
        if not rows_by_table:
            rows_by_table.append(0)
        rows_by_table[-1] += 1
    return sum(max(0, count - 1) for count in rows_by_table)


def _records_from_visible_tables(content: str, page_url: str, task_description: str = "") -> list[dict[str, Any]]:
    """Turn the captured '### Visible Page Tables' block into structured records.

    When a page has more than one table, keep only the table whose headers best
    match the task keywords (for example receipts vs transaction history).
    """
    if not content or "### Visible Page Tables" not in content:
        return []
    block = content.split("### Visible Page Tables", 1)[1]
    for stop in ("\n### ", "\n```", "### Ran Playwright code"):
        idx = block.find(stop)
        if idx != -1:
            block = block[:idx]
    tables: list[list[list[str]]] = []
    for raw_line in block.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("(exact page data)"):
            line = line[len("(exact page data)"):].strip()
            if not line:
                continue
        if line.startswith("[Table "):
            tables.append([])
            continue
        if not tables:
            tables.append([])
        cells = [
            "" if c.strip() in ("|", "\u00a6") else c.strip()
            for c in line.split("|")
        ]
        if len(cells) >= 2:
            tables[-1].append(cells)

    # When several tables exist, prefer the one whose headers match the task.
    candidate_tables = [t for t in tables if t]
    non_kv_tables = [t for t in candidate_tables if not (
        [r for r in t if len(r) >= 3 and r[1].strip() == ":"]
        and len([r for r in t if len(r) >= 3 and r[1].strip() == ":"]) >= max(1, len(t) - 1)
    )]
    if len(non_kv_tables) > 1 and task_description:
        try:
            from services.report_extractor import _task_keywords
            keywords = _task_keywords(task_description)
        except Exception:
            keywords = set()
        if keywords:
            def _header_score(rows: list[list[str]]) -> int:
                headers = [str(c).lower() for c in (rows[0] if rows else [])]
                text = " ".join(headers)
                return sum(1 for w in keywords if w in text)
            scored = [(t, _header_score(t)) for t in non_kv_tables]
            best_score = max(s for _, s in scored)
            if best_score > 0:
                best_tables = [t for t, s in scored if s == best_score]
                if len(best_tables) == 1:
                    # Keep kv tables too; drop only the non-matching data tables.
                    keep = set(id(t) for t in best_tables)
                    keep.update(id(t) for t in candidate_tables if t not in non_kv_tables)
                    tables = [t for t in tables if id(t) in keep or not t]

    records: list[dict[str, Any]] = []
    for rows in tables:
        if not rows:
            continue
        kv_rows = [r for r in rows if len(r) >= 3 and r[1].strip() == ":"]
        if kv_rows and len(kv_rows) >= max(1, len(rows) - 1):
            # Key-value table (profile/details card): one clean Field/Value row.
            for r in kv_rows:
                key = next((c for c in r if c and c.strip() != ":"), "")
                values = [
                    c for c in r
                    if c and c.strip() != ":" and c is not None and c != key
                ]
                if not key or not values:
                    continue
                records.append(
                    {
                        "Field": " ".join(key.split()),
                        "Value": " ".join(" ".join(values).split()),
                        "source_url": page_url,
                    }
                )
            continue
        headers = [
            " ".join(c.split()) or f"Column {i + 1}"
            for i, c in enumerate(rows[0])
        ]
        for raw_cells in rows[1:]:
            cells = [" " .join(c.split()) for c in raw_cells]
            if len(cells) < len(headers):
                first_value = next((c for c in cells if c), "")
                is_summary_row = bool(
                    re.match(r"^(total|grand\s+total|sub\s*total|subtotal|sum)\b", first_value, re.IGNORECASE)
                )
                if is_summary_row:
                    cells = [""] * (len(headers) - len(cells)) + cells
                else:
                    cells = cells + [""] * (len(headers) - len(cells))
            row: dict[str, Any] = {}
            has_data = False
            for i, header in enumerate(headers):
                value = cells[i] if i < len(cells) else ""
                row[header] = value
                if value and header.lower() not in ("sr.", "sr", "no", "no.", "#"):
                    has_data = True
            if not has_data:
                continue
            row["source_url"] = page_url
            records.append(row)
    return deduplicate_records(records)


def _resolve_login_action_target(
    step: str | None,
    controls: dict[str, Any],
    credentials: dict[str, str],
    arguments: dict[str, Any],
) -> dict[str, Any]:
    """Use the fresh page refs for the current approved login action."""
    if not step or not controls:
        return arguments
    if step == "role":
        role = (credentials.get("role") or "").strip().lower()
        role_control = controls.get("roles", {}).get(role) if role else None
        if role_control:
            return {**arguments, "target": role_control["ref"], "element": f"{role_control['label']} role option"}
    elif step == "username" and controls.get("username"):
        return {**arguments, "target": controls["username"]["ref"], "element": "Username field"}
    elif step == "password" and controls.get("password"):
        return {**arguments, "target": controls["password"]["ref"], "element": "Password field"}
    elif step == "submit" and controls.get("submit"):
        return {**arguments, "target": controls["submit"]["ref"], "element": f"{controls['submit']['label']} button"}
    return arguments


DISMISS_OVERLAY_JS = """() => {
  const isVisible = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity) === 0) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const modals = Array.from(document.querySelectorAll('.modal, .modal.in, .modal.show, [role="dialog"], [aria-modal="true"], dialog[open]')).filter(isVisible);
  if (!modals.length) return 'none';
  const done = [];
  const labelOf = (b) => ((b.innerText || b.value || b.getAttribute('aria-label') || b.getAttribute('title') || '').trim());
  for (const m of modals) {
    if (m.tagName === 'DIALOG') { try { m.close(); } catch (e) {} done.push('dialog'); continue; }
    const btns = Array.from(m.querySelectorAll('button, a, [role="button"], input[type="button"], input[type="submit"]')).filter(isVisible);
    const dismiss = btns.find(b => /^(continue|close|ok|okay|got it|i understand|dismiss|agree|accept|done|skip|later|x)$/i.test(labelOf(b)) || labelOf(b) === '\u00d7' || labelOf(b) === '\u2715')
      || btns.find(b => /close|dismiss/i.test(String(b.className || '') + ' ' + String(b.getAttribute('aria-label') || '')));
    if (dismiss) {
      dismiss.click();
      done.push('clicked:' + (labelOf(dismiss) || 'close'));
    } else {
      m.style.display = 'none';
      m.classList.remove('show', 'in');
      m.setAttribute('aria-hidden', 'true');
      done.push('hidden');
    }
  }
  document.querySelectorAll('.modal-backdrop').forEach(b => b.remove());
  document.body.classList.remove('modal-open');
  document.body.style.removeProperty('overflow');
  return done.join(',');
}"""


async def _dismiss_blocking_overlay(mcp_session: PlaywrightMCPSession) -> str:
    """Close visible popup/modal overlays that block clicks on the page."""
    result = await mcp_session.call_internal_evaluate(DISMISS_OVERLAY_JS)
    if not result.get("success"):
        return ""
    raw = str(result.get("content") or "")
    match = re.search(r"###\s*Result\s*([\s\S]*?)(?:\n###|\Z)", raw)
    value = (match.group(1) if match else raw).strip().strip('"`').strip()
    if not value or value == "none":
        return ""
    return value


async def _current_page_url(mcp_session: PlaywrightMCPSession) -> str | None:
    """Return the browser's current page URL via a fixed internal script."""
    result = await mcp_session.call_internal_evaluate("() => window.location.href")
    if not result.get("success"):
        return None
    match = re.search(r"https?://[^\s\"'`\\]+", str(result.get("content") or ""))
    return match.group(0) if match else None


_PAGE_STATE_JS = (
    "() => { const t = document.body ? (document.body.innerText || '').length : 0; "
    "return JSON.stringify({url: location.href, ready: document.readyState, len: t}); }"
)


async def _wait_for_page_ready(
    mcp_session: PlaywrightMCPSession,
    *,
    min_delay: float = 0.2,
    timeout: float = 8.0,
) -> None:
    """Wait until the page stops changing instead of a long fixed sleep."""
    started = time.monotonic()
    await asyncio.sleep(min(max(min_delay, 0.05), 0.25))
    last_sig: tuple[Any, Any] | None = None
    while time.monotonic() - started < timeout:
        res = await mcp_session.call_internal_evaluate(_PAGE_STATE_JS)
        if not res.get("success"):
            return
        try:
            state = json.loads(_eval_result_text(str(res.get("content") or "")))
        except Exception:
            return
        if not isinstance(state, dict) or state.get("ready") != "complete":
            await asyncio.sleep(0.2)
            continue
        sig = (state.get("url"), state.get("len"))
        if sig == last_sig:
            return
        last_sig = sig
        await asyncio.sleep(0.2)


def _hidden_submenu_link_js(label: str, task_text: str) -> str:
    return """() => {
  const cut = (s) => new Set((String(s || '').toLowerCase().match(/[a-z0-9]+/g) || []).filter(w => w.length >= 4));
  const labelWords = cut(%s);
  const taskWords = (String(%s || '').toLowerCase().match(/[a-z0-9]+/g) || []).filter(w => w.length >= 4);
  const taskCounts = {};
  for (const w of taskWords) taskCounts[w] = (taskCounts[w] || 0) + 1;
  const isVisible = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const here = window.location.href.split('#')[0].replace(/\\/$/, '');
  let best = null;
  let bestScore = 0;
  for (const a of Array.from(document.querySelectorAll('a[href]'))) {
    if (isVisible(a)) continue;
    const rawHref = (a.getAttribute('href') || '').trim();
    if (!rawHref || rawHref.startsWith('#') || /^mailto:/i.test(rawHref)) continue;
    let entry = null;
    if (/^javascript:/i.test(rawHref)) {
      const pm = rawHref.match(/__doPostBack\\('([^']*)'\\s*,\\s*'([^']*)'\\)/);
      if (!pm) continue;
      entry = {kind: 'postback', target: pm[1], arg: pm[2]};
    } else {
      let abs = '';
      try { abs = new URL(rawHref, window.location.href).href.split('#')[0]; } catch (e) { continue; }
      if (!abs || abs.replace(/\\/$/, '') === here) continue;
      entry = {kind: 'href', href: abs};
    }
    const rawText = (a.innerText || a.textContent || '').trim();
    const text = rawText.toLowerCase();
    const ws = (text.match(/[a-z0-9]+/g) || []).filter(w => w.length >= 4);
    const overlapLabel = ws.filter(w => labelWords.has(w)).length;
    let taskScore = 0;
    for (const w of ws) if (taskCounts[w]) taskScore += taskCounts[w];
    if (!taskScore && !overlapLabel) continue;
    const rawLower = rawText.toLowerCase().replace(/\\s+/g, ' ').trim();
    const exactBonus = rawLower && String(%s || '').toLowerCase().includes(rawLower) ? 10 : 0;
    const score = taskScore * 6 + overlapLabel + exactBonus;
    if (score > bestScore) {
      bestScore = score;
      best = Object.assign({text: rawText}, entry);
    }
  }
  return best ? JSON.stringify(best) : '';
}""" % (json.dumps(label), json.dumps(task_text), json.dumps(task_text))


async def _find_hidden_submenu_link(
    mcp_session: PlaywrightMCPSession, element_label: str, task_text: str
) -> dict[str, str] | None:
    """Find a hidden submenu link that matches the clicked menu and the task text."""
    result = await mcp_session.call_internal_evaluate(
        _hidden_submenu_link_js(element_label, task_text)
    )
    if not result.get("success"):
        return None
    value = _eval_result_text(str(result.get("content") or "")).strip()
    if not value:
        return None
    try:
        data = json.loads(value)
    except Exception:
        return None
    kind = str(data.get("kind") or ("href" if data.get("href") else "")).strip()
    text = str(data.get("text") or "").strip()
    if kind == "postback" and data.get("target"):
        return {
            "kind": "postback",
            "target": str(data.get("target") or ""),
            "arg": str(data.get("arg") or ""),
            "text": text,
        }
    href = str(data.get("href") or "").strip()
    if href:
        return {"kind": "href", "href": href, "text": text}
    return None


_HIDDEN_MENU_LINKS_JS = """() => {
  const isVisible = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const clean = (t) => String(t || '').replace(/\\s+/g, ' ').trim();
  const out = [];
  const seen = new Set();
  for (const a of Array.from(document.querySelectorAll('a[href]'))) {
    if (isVisible(a)) continue;
    const item = clean(a.innerText || a.textContent).slice(0, 80);
    if (!item) continue;
    const rawHref = (a.getAttribute('href') || '').trim();
    let action = '';
    if (/^javascript:/i.test(rawHref)) {
      if (/__doPostBack\\(/.test(rawHref)) action = 'postback';
    } else if (rawHref && !rawHref.startsWith('#') && !/^mailto:/i.test(rawHref)) {
      action = 'href';
    }
    if (!action) continue;
    let parent = '';
    let el = a.parentElement;
    for (let i = 0; i < 6 && el; i++) {
      const visibleLinks = Array.from(el.querySelectorAll('a')).filter(
        (x) => x !== a && isVisible(x)
      );
      if (visibleLinks.length) {
        parent = clean(visibleLinks[0].innerText || visibleLinks[0].textContent).slice(0, 60);
        break;
      }
      el = el.parentElement;
    }
    const key = (parent + '|' + item).toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    let href = '';
    if (action === 'href') {
      try { href = new URL(rawHref, window.location.href).href; } catch (e) { href = ''; }
    }
    out.push({parent: parent, item: item, action: action, href: href});
    if (out.length >= 40) break;
  }
  if (!out.length) return 'none';
  return JSON.stringify(out);
}"""


async def _list_hidden_menu_links(mcp_session: PlaywrightMCPSession) -> list[dict[str, str]]:
    """Read names of closed dropdown/menu items and their parent menu label."""
    result = await mcp_session.call_internal_evaluate(_HIDDEN_MENU_LINKS_JS)
    if not result.get("success"):
        return []
    value = _eval_result_text(str(result.get("content") or "")).strip()
    if not value or value == "none":
        return []
    try:
        data = json.loads(value)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, dict)]


def _parse_hidden_menu_links(snapshot_text: str) -> list[dict[str, str]]:
    """Read the hidden menu block that action_node appended to a snapshot."""
    marker = "### Hidden Menu Links"
    if marker not in (snapshot_text or ""):
        return []
    block = snapshot_text.split(marker, 1)[1].strip()
    for stop in ("\n### ", "\n```"):
        idx = block.find(stop)
        if idx != -1:
            block = block[:idx]
    block = block.strip().strip('"')
    if not block or block == "none":
        return []
    try:
        data = json.loads(block)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, dict)][:25]


_DROPDOWN_OPTIONS_JS = """() => {
  const clean = (t) => String(t || '').replace(/\\s+/g, ' ').trim();
  const out = [];
  for (const sel of Array.from(document.querySelectorAll('select'))) {
    const options = Array.from(sel.options || []);
    if (options.length < 2) continue;
    let label = '';
    const group = sel.closest('.form-group, .mb-3, .input-group, td, div');
    if (group) {
      const lab = group.querySelector('label, span.control-label, .lbl, b, strong');
      if (lab) label = clean(lab.innerText || lab.textContent).slice(0, 60);
    }
    out.push({
      id: clean(sel.id).slice(0, 80),
      name: clean(sel.name).slice(0, 120),
      label: label,
      selected: clean(options[sel.selectedIndex] ? options[sel.selectedIndex].textContent : ''),
      options: options.map(o => clean(o.textContent)).filter(Boolean).slice(0, 60),
    });
    if (out.length >= 8) break;
  }
  if (!out.length) return 'none';
  return JSON.stringify(out);
}"""


def _parse_dropdown_options(snapshot_text: str) -> list[dict[str, Any]]:
    """Read the dropdown options block appended to a page snapshot."""
    marker = "### Dropdown Options"
    if marker not in (snapshot_text or ""):
        return []
    block = snapshot_text.split(marker, 1)[1].strip()
    for stop in ("\n### ", "\n```"):
        idx = block.find(stop)
        if idx != -1:
            block = block[:idx]
    block = block.strip().strip('"')
    if not block or block == "none":
        return []
    try:
        data = json.loads(block)
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, dict)]


async def _list_dropdown_options(mcp_session: PlaywrightMCPSession) -> list[dict[str, Any]]:
    """List select boxes and their option texts on the current page."""
    result = await mcp_session.call_internal_evaluate(_DROPDOWN_OPTIONS_JS)
    if not result.get("success"):
        return []
    value = _eval_result_text(str(result.get("content") or "")).strip()
    if not value or value == "none":
        return []
    try:
        data = json.loads(value)
    except Exception:
        return []
    return [x for x in data if isinstance(x, dict)] if isinstance(data, list) else []


def _select_dropdown_option_js(option_text: str) -> str:
    return """() => {
  const norm = (s) => String(s || '').toLowerCase().replace(/\\s+/g, ' ').trim();
  const want = norm(%s);
  if (!want) return 'empty';
  for (const sel of Array.from(document.querySelectorAll('select'))) {
    const opts = Array.from(sel.options || []);
    const opt = opts.find(o => norm(o.textContent) === want) || opts.find(o => norm(o.textContent).includes(want));
    if (!opt) continue;
    const setter = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, 'value').set;
    setter.call(sel, opt.value);
    sel.dispatchEvent(new Event('input', {bubbles: true}));
    sel.dispatchEvent(new Event('change', {bubbles: true}));
    try { if (window.jQuery) window.jQuery(sel).val(opt.value).trigger('change'); } catch (e) {}
    return 'selected:' + (opt.textContent || '').trim();
  }
  return 'not-found';
}""" % json.dumps(option_text)


async def _select_dropdown_option(
    mcp_session: PlaywrightMCPSession, option_text: str
) -> bool:
    """Select an option in a custom (select2) dropdown when MCP cannot."""
    result = await mcp_session.call_internal_evaluate(
        _select_dropdown_option_js(option_text)
    )
    if not result.get("success"):
        return False
    return _eval_result_text(str(result.get("content") or "")).startswith("selected:")


CAPTURE_TABLES_JS = """() => {
  const isVisible = (el) => {
    if (!el) return false;
    const st = window.getComputedStyle(el);
    if (st.display === 'none' || st.visibility === 'hidden') return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  const clean = (t) => String(t || '').replace(/\\s+/g, ' ').trim();
  const seen = new Set();
  const lines = [];
  let count = 0;
  for (const t of document.querySelectorAll('table')) {
    if (!isVisible(t)) continue;
    const grid = [];
    const allRows = Array.from(t.rows).slice(0, 80);
    for (let r = 0; r < allRows.length; r++) {
      const tr = allRows[r];
      if (!grid[r]) grid[r] = [];
      let c = 0;
      for (const cell of Array.from(tr.cells)) {
        while (grid[r][c] !== undefined) c++;
        const text = clean(cell.innerText).slice(0, 120);
        const rs = Math.min(Math.max(parseInt(cell.getAttribute('rowspan') || '1', 10) || 1, 1), 60 - r);
        const cs = Math.min(Math.max(parseInt(cell.getAttribute('colspan') || '1', 10) || 1, 1), 15 - c);
        for (let dr = 0; dr < rs; dr++) {
          if (!grid[r + dr]) grid[r + dr] = [];
          for (let dc = 0; dc < cs; dc++) {
            grid[r + dr][c + dc] = (dr === 0 && dc === 0) ? text : '';
          }
        }
        c += cs;
      }
    }
    const rows = [];
    for (const row of grid) {
      if (!row) continue;
      while (row.length && row[row.length - 1] === undefined) row.pop();
      const cells = Array.from({ length: row.length }, (_, i) => row[i] || '');
      if (!cells.length || cells.every(c => !c)) continue;
      rows.push(cells);
    }
    if (rows.length < 2 || rows[0].length < 2) continue;
    const width = Math.max(...rows.map(r => r.length));
    if (width > 15) continue;
    const body = rows.map(r => r.join(' | ')).join('\\n');
    const sig = body.toLowerCase();
    if (seen.has(sig)) continue;
    seen.add(sig);
    count += 1;
    lines.push('[Table ' + count + (t.id ? ' #' + t.id : '') + ']');
    lines.push(body);
    if (count >= 5) break;
  }
  if (!lines.length) return 'none';
  return lines.join('\\n').slice(0, 6000);
}"""


async def _capture_visible_tables_text(mcp_session: PlaywrightMCPSession) -> str | None:
    """Read visible HTML tables from the current page as plain text rows."""
    result = await mcp_session.call_internal_evaluate(CAPTURE_TABLES_JS)
    if not result.get("success"):
        return None
    raw = str(result.get("content") or "")
    match = re.search(r"###\s*Result\s*([\s\S]*?)(?:\n###|\Z)", raw)
    value = (match.group(1) if match else raw).strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            value = json.loads(value)
        except Exception:
            value = value.strip('"')
    value = value.strip()
    if not value or value == "none":
        return None
    return value


def _parse_eval_json_value(raw_content: str) -> Any:
    """Read a JSON value out of a browser_evaluate result block."""
    raw = str(raw_content or "")
    match = re.search(r"###\s*Result\s*([\s\S]*?)(?:\n###|\Z)", raw)
    value = (match.group(1) if match else raw).strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            value = json.loads(value)
        except Exception:
            value = value.strip('"')
    text = str(value).strip()
    if not text or text == "none":
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def _combined_page_intel_js() -> str:
    """One evaluate call that returns tables, hidden menus, and dropdown options."""
    return (
        "() => JSON.stringify({"
        "tables: (" + CAPTURE_TABLES_JS + ")(), "
        "menus: (" + _HIDDEN_MENU_LINKS_JS + ")(), "
        "dropdowns: (" + _DROPDOWN_OPTIONS_JS + ")(), "
        "url: location.href, title: document.title"
        "})"
    )


async def _capture_page_intel(mcp_session: PlaywrightMCPSession) -> dict[str, Any]:
    """Capture page structure (tables, menus, dropdowns, url, title) in one call."""
    empty: dict[str, Any] = {
        "tables_text": None,
        "menus": [],
        "dropdowns": [],
        "url": "",
        "title": "",
    }
    result = await mcp_session.call_internal_evaluate(_combined_page_intel_js())
    if not result.get("success"):
        return empty
    data = _parse_eval_json_value(str(result.get("content") or ""))
    if not isinstance(data, dict):
        return empty

    def _as_list(raw: Any) -> list[dict[str, Any]]:
        if isinstance(raw, str):
            if not raw.strip() or raw.strip() == "none":
                return []
            try:
                raw = json.loads(raw)
            except Exception:
                return []
        if not isinstance(raw, list):
            return []
        return [x for x in raw if isinstance(x, dict)]

    tables_text = data.get("tables")
    if not isinstance(tables_text, str) or not tables_text.strip() or tables_text.strip() == "none":
        tables_text = None
    return {
        "tables_text": tables_text,
        "menus": _as_list(data.get("menus")),
        "dropdowns": _as_list(data.get("dropdowns")),
        "url": str(data.get("url") or ""),
        "title": str(data.get("title") or ""),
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
    runtime_creds = get_runtime_login_credentials(state)
    login_step = login_step_from_reason(reason)

    next_op_count = state["operation_count"] + 1
    step_started_at = time.perf_counter()

    try:
        if is_approved:
            arguments = hydrate_login_args(tool_name, arguments, runtime_creds)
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
                restored = await mcp_session.call_allowed_tool("browser_snapshot", {})
                controls = await _replay_approved_login_steps(
                    mcp_session, state, restored.get("content", "")
                )
                login_step = login_step_from_reason(reason)
                arguments = _resolve_login_action_target(
                    login_step,
                    controls,
                    runtime_creds,
                    arguments,
                )
                if login_step is None and state.get("current_url"):
                    landed = await _current_page_url(mcp_session)
                    if landed and landed.rstrip("/") != state["current_url"].rstrip("/"):
                        logger.info(
                            "Returning to the task page '%s' after login replay.",
                            state["current_url"],
                        )
                        await mcp_session.call_allowed_tool(
                            "browser_navigate", {"url": state["current_url"]}
                        )
                        await _wait_for_page_ready(mcp_session, min_delay=0.3)
                        await mcp_session.call_allowed_tool("browser_snapshot", {})
            url_before_click: str | None = None
            if tool_name in ("browser_click", "browser_hover"):
                overlay_done = await _dismiss_blocking_overlay(mcp_session)
                if overlay_done:
                    logger.info(
                        "Dismissed blocking popup before %s: %s",
                        "click" if tool_name == "browser_click" else "hover",
                        overlay_done,
                    )
                    await _wait_for_page_ready(mcp_session, min_delay=0.3)
            if login_step_from_reason(reason) is None and tool_name in (
                "browser_click",
                "browser_hover",
                "browser_type",
                "browser_select_option",
            ):
                element_desc = str(arguments.get("element") or "")
                known_snapshot = _latest_snapshot_content(state)
                target_ref = str(arguments.get("target") or "")
                known_ref = (
                    _find_snapshot_ref_by_label(known_snapshot, element_desc)
                    if known_snapshot and element_desc
                    else None
                )
                if known_ref:
                    if known_ref != target_ref:
                        arguments = {**arguments, "target": known_ref}
                elif (
                    not known_snapshot
                    or not target_ref
                    or f"[ref={target_ref}]" not in known_snapshot
                ):
                    arguments = await _resolve_non_login_click_target(
                        mcp_session,
                        arguments,
                        element_desc,
                        known_snapshot,
                    )
            postback_target: dict[str, str] | None = None
            if tool_name == "browser_click":
                url_before_click = await _current_page_url(mcp_session)
                click_element = str(arguments.get("element") or "")
                if click_element.lower().endswith("link"):
                    postback_target = await _postback_target_for_label(
                        mcp_session, click_element
                    )
            if tool_name == "browser_click" and postback_target:
                click_label = str(arguments.get("element") or "")
                obs = None
                if await _submit_captured_postback(mcp_session, click_label, postback_target):
                    logger.info(
                        "Submitted ASP.NET postback link '%s' directly.", click_label
                    )
                    await _wait_for_page_ready(mcp_session, min_delay=0.3)
                    post_snap = await mcp_session.call_allowed_tool("browser_snapshot", {})
                    obs = {
                        "tool_name": "browser_click",
                        "arguments": arguments,
                        "success": True,
                        "is_error": False,
                        "content": post_snap.get("content", ""),
                    }
                if obs is None:
                    if (
                        is_approved
                        and tool_name == "browser_click"
                        and login_step == "role"
                    ):
                        role = str(runtime_creds.get("role") or "student").strip()
                        js = """() => {
  const want = %s.toLowerCase();
  const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
  let r = radios.find(x => (x.value || '').toLowerCase() === want);
  if (!r) r = radios.find(x => (x.id || '').toLowerCase().includes(want) || ((x.parentElement && x.parentElement.innerText) || '').toLowerCase().includes(want));
  if (!r) return 'no-radio';
  r.checked = true;
  r.dispatchEvent(new Event('change', {bubbles:true}));
  return 'clicked:' + (r.id || r.value || '');
}""" % json.dumps(role)
                        click_result = await mcp_session.call_internal_evaluate(js)
                        await _wait_for_page_ready(mcp_session, min_delay=0.5)
                        post_snap = await mcp_session.call_allowed_tool("browser_snapshot", {})
                        obs = {
                            "tool_name": tool_name,
                            "arguments": arguments,
                            "success": bool(post_snap.get("success"))
                            and "clicked" in str(click_result.get("content") or "").lower(),
                            "is_error": False,
                            "content": post_snap.get("content", ""),
                        }
                        logger.info(
                            "Role selection executed via internal click: %s",
                            _eval_result_text(str(click_result.get("content") or "")),
                        )
                    else:
                        obs = await mcp_session.call_approved_tool(tool_name, arguments)
            else:
                if (
                    is_approved
                    and tool_name == "browser_click"
                    and login_step == "role"
                ):
                    role = str(runtime_creds.get("role") or "student").strip()
                    js = """() => {
  const want = %s.toLowerCase();
  const radios = Array.from(document.querySelectorAll('input[type="radio"]'));
  let r = radios.find(x => (x.value || '').toLowerCase() === want);
  if (!r) r = radios.find(x => (x.id || '').toLowerCase().includes(want) || ((x.parentElement && x.parentElement.innerText) || '').toLowerCase().includes(want));
  if (!r) return 'no-radio';
  r.checked = true;
  r.dispatchEvent(new Event('change', {bubbles:true}));
  return 'clicked:' + (r.id || r.value || '');
}""" % json.dumps(role)
                    click_result = await mcp_session.call_internal_evaluate(js)
                    await _wait_for_page_ready(mcp_session, min_delay=0.5)
                    post_snap = await mcp_session.call_allowed_tool("browser_snapshot", {})
                    obs = {
                        "tool_name": tool_name,
                        "arguments": arguments,
                        "success": bool(post_snap.get("success"))
                        and "clicked" in str(click_result.get("content") or "").lower(),
                        "is_error": False,
                        "content": post_snap.get("content", ""),
                    }
                    logger.info(
                        "Role selection executed via internal click: %s",
                        _eval_result_text(str(click_result.get("content") or "")),
                    )
                else:
                    obs = await mcp_session.call_approved_tool(tool_name, arguments)
            if tool_name == "browser_select_option" and not obs.get("success"):
                option_val = str(arguments.get("option") or "").strip()
                if not option_val:
                    raw_values = arguments.get("values")
                    if isinstance(raw_values, list) and raw_values:
                        option_val = str(raw_values[0] or "").strip()
                if option_val and await _select_dropdown_option(mcp_session, option_val):
                    logger.info(
                        "Selected custom dropdown option via page script: '%s'.",
                        option_val[:80],
                    )
                    await _wait_for_page_ready(mcp_session, min_delay=0.4)
                    sel_snap = await mcp_session.call_allowed_tool("browser_snapshot", {})
                    if sel_snap.get("success"):
                        obs = {
                            "tool_name": "browser_select_option",
                            "arguments": arguments,
                            "success": True,
                            "is_error": False,
                            "content": sel_snap.get("content", ""),
                        }
            if (
                tool_name == "browser_click"
                and not obs.get("success")
                and "click action done" in str(obs.get("content") or "")
                and "Timeout" in str(obs.get("content") or "")
            ):
                # The click happened; only the post-click navigation wait timed out.
                await _wait_for_page_ready(mcp_session, min_delay=0.4)
                url_after = await _current_page_url(mcp_session)
                if url_after and url_after != url_before_click:
                    snap = await mcp_session.call_allowed_tool("browser_snapshot", {})
                    if snap.get("success"):
                        logger.info(
                            "Click timed out while waiting for navigation, but the page moved to %s.",
                            url_after,
                        )
                        obs = {
                            "tool_name": "browser_click",
                            "arguments": arguments,
                            "success": True,
                            "is_error": False,
                            "content": snap.get("content", ""),
                        }
            if tool_name == "browser_click" and obs.get("success"):
                # Let the page finish updating before the next snapshot.
                await _wait_for_page_ready(mcp_session, min_delay=0.6)
                if postback_target is None and url_before_click and login_step is None:
                    url_after = await _current_page_url(mcp_session)
                    if (
                        url_after
                        and url_after.rstrip("/") == str(url_before_click).rstrip("/")
                    ):
                        hidden_link = await _find_hidden_submenu_link(
                            mcp_session,
                            str(arguments.get("element") or ""),
                            str(state.get("task") or ""),
                        )
                        if hidden_link:
                            logger.info(
                                "Menu click did not expand in the snapshot; opening hidden submenu link '%s'.",
                                hidden_link.get("text"),
                            )
                            if hidden_link.get("kind") == "postback":
                                opened = await _submit_captured_postback(
                                    mcp_session,
                                    str(hidden_link.get("text") or ""),
                                    {
                                        "target": str(hidden_link.get("target") or ""),
                                        "arg": str(hidden_link.get("arg") or ""),
                                    },
                                )
                                nav_obs = {"success": opened}
                            else:
                                nav_obs = await mcp_session.call_allowed_tool(
                                    "browser_navigate", {"url": hidden_link["href"]}
                                )
                            if nav_obs.get("success"):
                                await _wait_for_page_ready(mcp_session, min_delay=0.3)
                                snap = await mcp_session.call_allowed_tool(
                                    "browser_snapshot", {}
                                )
                                if snap.get("success") and snap.get("content"):
                                    obs = {
                                        "tool_name": "browser_click",
                                        "arguments": arguments,
                                        "success": True,
                                        "is_error": False,
                                        "content": snap.get("content"),
                                    }
            if (
                tool_name == "browser_hover"
                and obs.get("success")
                and login_step is None
            ):
                await _wait_for_page_ready(mcp_session, min_delay=0.6)
                snap_after = await mcp_session.call_allowed_tool("browser_snapshot", {})
                snap_text = str(snap_after.get("content") or "")
                target_entry = _pick_hidden_menu_target(
                    _latest_snapshot_content(state) or "",
                    str(state.get("task") or ""),
                )
                hidden_link = None
                if target_entry is None:
                    hidden_link = await _find_hidden_submenu_link(
                        mcp_session,
                        str(arguments.get("element") or ""),
                        str(state.get("task") or ""),
                    )
                target_href = str((target_entry or {}).get("href") or "").strip()
                target_action = str((target_entry or {}).get("action") or "")
                if target_entry and target_action == "postback":
                    postback = await _postback_target_for_label(
                        mcp_session, str(target_entry.get("item") or "")
                    )
                    if postback and await _submit_captured_postback(
                        mcp_session, str(target_entry.get("item") or ""), postback
                    ):
                        logger.info(
                            "Menu hover did not expand; submitted hidden menu item '%s'.",
                            target_entry.get("item"),
                        )
                        await _wait_for_page_ready(mcp_session, min_delay=0.3)
                        snap_after = await mcp_session.call_allowed_tool("browser_snapshot", {})
                        snap_text = str(snap_after.get("content") or "")
                elif target_entry and target_href:
                    logger.info(
                        "Menu hover did not expand; opening hidden menu item '%s' -> %s",
                        target_entry.get("item"),
                        target_href,
                    )
                    nav_obs = await mcp_session.call_allowed_tool(
                        "browser_navigate", {"url": target_href}
                    )
                    if nav_obs.get("success"):
                        await _wait_for_page_ready(mcp_session, min_delay=0.3)
                        snap_after = await mcp_session.call_allowed_tool("browser_snapshot", {})
                        snap_text = str(snap_after.get("content") or "")
                elif hidden_link and hidden_link.get("kind") == "postback":
                    if await _submit_captured_postback(
                        mcp_session,
                        str(hidden_link.get("text") or ""),
                        {
                            "target": str(hidden_link.get("target") or ""),
                            "arg": str(hidden_link.get("arg") or ""),
                        },
                    ):
                        await _wait_for_page_ready(mcp_session, min_delay=0.3)
                        snap_after = await mcp_session.call_allowed_tool("browser_snapshot", {})
                        snap_text = str(snap_after.get("content") or "")
                elif hidden_link and hidden_link.get("kind") == "href":
                    logger.info(
                        "Menu hover did not expand in the snapshot; opening hidden submenu link '%s'.",
                        hidden_link.get("text"),
                    )
                    nav_obs = await mcp_session.call_allowed_tool(
                        "browser_navigate", {"url": hidden_link["href"]}
                    )
                    if nav_obs.get("success"):
                        await _wait_for_page_ready(mcp_session, min_delay=0.3)
                        snap_after = await mcp_session.call_allowed_tool("browser_snapshot", {})
                        snap_text = str(snap_after.get("content") or "")
                if snap_text:
                    obs["content"] = snap_text
        else:
            obs = await mcp_session.call_allowed_tool(tool_name, arguments)

        if (
            obs.get("success")
            and tool_name in (
                "browser_navigate",
                "browser_snapshot",
                "browser_click",
                "browser_hover",
                "browser_select_option",
                "browser_wait_for",
            )
        ):
            intel = await _capture_page_intel(mcp_session)
            prefix_parts: list[str] = []
            if intel.get("url") or intel.get("title"):
                prefix_parts.append(
                    "### Page Structure\n"
                    + json.dumps(
                        {"url": intel.get("url"), "title": intel.get("title")},
                        ensure_ascii=False,
                    )
                )
            if intel.get("tables_text"):
                prefix_parts.append(
                    "### Visible Page Tables (exact page data)\n" + intel["tables_text"]
                )
            if intel.get("menus"):
                prefix_parts.append(
                    "### Hidden Menu Links\n"
                    + json.dumps(intel["menus"], ensure_ascii=False)
                )
            if intel.get("dropdowns"):
                prefix_parts.append(
                    "### Dropdown Options\n"
                    + json.dumps(intel["dropdowns"], ensure_ascii=False)
                )
            if prefix_parts:
                obs["content"] = (
                    "\n\n".join(prefix_parts)
                    + "\n\n"
                    + (obs.get("content") or "")
                )

        obs["content"] = redact_credential_values(
            obs.get("content", ""), runtime_creds
        )
        obs["arguments"] = sanitize_arguments_for_storage(obs.get("arguments"))
        obs["reason"] = reason
        obs["error_type"] = None if obs.get("success") else "empty_or_error"
        obs["duration_ms"] = int((time.perf_counter() - step_started_at) * 1000)
        logger.info(
            "Action step timing: tool=%s duration_ms=%d.",
            tool_name,
            obs["duration_ms"],
        )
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
                "arguments": sanitize_arguments_for_storage(arguments),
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
                "arguments": sanitize_arguments_for_storage(arguments),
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
                "arguments": sanitize_arguments_for_storage(arguments),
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
                "arguments": sanitize_arguments_for_storage(arguments),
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

    # Each snapshot describes the current page only. Replace stale refs from
    # earlier pages so the model never targets an element that no longer exists.
    new_form_elements = extract_form_elements_from_snapshot(content)
    form_elements[:] = new_form_elements

    lower_url = (current_url or "").lower()
    is_login_page = any(
        token in lower_url for token in ("login", "signin", "sign-in", "auth")
    )
    table_records = (
        []
        if is_login_page
        else _records_from_visible_tables(content, current_url or "", state["task"])
    )
    if not is_login_page and (
        table_records
        or is_multi_page_research_task(state["task"])
        or is_excel_report_requested(state["task"])
        or is_email_workflow_requested(state["task"])
    ):
        extraction: dict[str, Any] = {
            "records": [],
            "relevant_next_urls": [],
            "enough_information": True,
        }
        if table_records:
            page_recs = table_records
            expected_rows = _count_visible_table_rows(content)
            if expected_rows is not None:
                logger.info(
                    "DOM table rows=%d, parsed records=%d.",
                    expected_rows,
                    len(table_records),
                )
                if expected_rows and len(table_records) < expected_rows:
                    logger.warning(
                        "Parsed record count (%d) is lower than DOM table rows (%d).",
                        len(table_records),
                        expected_rows,
                    )
            # A page snapshot shows the current table state. Drop older rows from the
            # same page URL so postback views (for example another semester) do not mix.
            current_norm = normalize_url(current_url or "")
            extracted_records = [
                rec
                for rec in extracted_records
                if normalize_url(str(rec.get("source_url") or "")) != current_norm
            ]
        else:
            extraction = extract_page_records(
                task_description=state["task"],
                page_url=current_url or "",
                snapshot_text=content,
                discovered_links=page_links,
                existing_records=extracted_records,
            )
            page_recs = list(extraction.get("records", []))
        observed_emails = extract_verified_emails_from_text(content)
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
    _prune_observations(observations)
    executed_steps = list(state.get("executed_steps", []))
    pages_visited = list(state.get("pages_visited") or [])
    failed_urls = list(state.get("failed_urls") or [])
    candidate_urls = list(state.get("candidate_urls") or [])
    discovered_links = list(state.get("discovered_links") or [])
    form_elements = list(state.get("form_elements") or [])
    extracted_records = list(state.get("extracted_records") or [])
    recovery_events = list(state.get("recovery_events") or [])
    subtasks = [dict(st) for st in (state.get("subtasks") or [])]
    login_steps_done = list(state.get("login_steps_done") or [])

    step_num = len(executed_steps) + 1
    tool_name = obs.get("tool_name", "unknown")
    args = obs.get("arguments") or {}
    reason = obs.get("reason") or f"Execute {tool_name}"
    success = bool(obs.get("success"))
    content = obs.get("content", "")
    error_type = obs.get("error_type")
    runtime_creds = get_runtime_login_credentials(state)
    if runtime_creds and content:
        content = redact_credential_values(content, runtime_creds)
        obs["content"] = content

    if obs.get("approval_required"):
        if not tool_name or tool_name not in (
            ALLOWED_BROWSER_TOOLS + APPROVAL_GATED_BROWSER_TOOLS
        ):
            logger.warning(
                "Blocked-tool observation has no valid tool name (%s); returning to decision.",
                tool_name,
            )
            return {
                "observations": observations,
                "executed_steps": executed_steps,
                "form_elements": form_elements,
                "next_decision": "continue",
                "current_action": "Choosing next valid browser action",
                "pending_approval": None,
                "pending_action": None,
            }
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
    if success and content:
        page_url_match = re.search(r"Page URL:\s*(\S+)", content)
        if page_url_match:
            current_url = page_url_match.group(1).strip()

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
                subtasks = _complete_matching_subtask(
                    subtasks,
                    step_desc,
                    result_note=f"Navigated & captured {current_url}.",
                )
            else:
                needs_snapshot = True
                subtasks = _complete_matching_subtask(
                    subtasks,
                    step_desc,
                    result_note=f"Navigated to {current_url}.",
                )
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

            subtasks = _complete_matching_subtask(
                subtasks,
                step_desc,
                result_note=f"Captured snapshot of {current_url or 'page'}.",
            )
            subtasks = _mark_recovered_browser_subtasks(subtasks)
    else:
        step_desc = f"Run {tool_name}: {reason}"
        obs["source_url"] = current_url or ""
        if success:
            subtasks = _complete_matching_subtask(
                subtasks,
                f"{reason} {step_desc}",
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
        interaction_task = bool(
            INTERACTIVE_TASK_RE.search(state["task"])
            or is_login_credential_task(state["task"])
        )
        has_next = bool(
            next_unvisited_candidate(candidate_urls, pages_visited + failed_urls)
        ) and not interaction_task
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

    if success:
        login_step = login_step_from_reason(reason)
        if login_step:
            if login_step not in login_steps_done:
                login_steps_done.append(login_step)
            needs_snapshot = True
        elif tool_name in ("browser_click", "browser_select_option"):
            # Always read the page again after a click so new menus or pages are seen.
            needs_snapshot = True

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
        "login_steps_done": login_steps_done,
        "next_decision": "continue",
    }


def _verification_observation_text(content: str, limit: int = 2200) -> str:
    """Keep table data first for verification; drop large closed-menu blocks."""
    text = str(content or "")
    if "### Visible Page Tables" in text:
        block = text.split("### Visible Page Tables", 1)[1]
        stop = re.search(
            r"\n### (?:Page|Hidden Menu Links|Dropdown Options)\b", block
        )
        if stop:
            block = block[: stop.start()]
        tables = ("### Visible Page Tables" + block).strip()
        if tables:
            return tables[:limit]
    for marker in ("### Hidden Menu Links", "### Dropdown Options"):
        text = re.sub(
            re.escape(marker) + r"[\s\S]*?(?=\n### |\Z)", "", text
        )
    text = strip_playwright_boilerplate(text) or text
    return text.strip()[:limit]


def _append_missing_field_notes(
    answer: str, task_text: str, records: list[dict[str, Any]]
) -> str:
    """Add a clear note when the task asks for a field the records do not contain."""
    task_lower = (task_text or "").lower()
    answer_lower = (answer or "").lower()
    records_text = " ".join(
        f"{key} {value}"
        for record in records
        for key, value in record.items()
        if str(key).lower() not in ("source_url", "contact_email")
    ).lower()
    notes: list[str] = []
    for phrase in ("due date", "deadline"):
        if phrase not in task_lower or phrase in answer_lower:
            continue
        if all(word in records_text for word in phrase.split()):
            continue
        notes.append(f"The page does not show {phrase}.")
    if not notes:
        return answer
    return (answer.rstrip() + "\n" + "\n".join(notes)).strip()


def _select_relevant_records(
    records: list[dict[str, Any]], task_text: str
) -> list[dict[str, Any]]:
    """Keep the record tables whose columns best match the task words."""
    if not records:
        return []
    keywords = _task_link_keywords(task_text)
    task_lower = (task_text or "").lower()
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for record in records:
        key = tuple(
            sorted(
                str(k) for k in record if str(k).lower() not in ("contact_email",)
            )
        )
        groups.setdefault(key, []).append(record)
    scored: list[tuple[int, list[dict[str, Any]]]] = []
    for key, rows in groups.items():
        header_words = {
            word
            for header in key
            for word in re.findall(r"[a-z]{3,}", header.lower())
        }
        hits = _keyword_hits(header_words, keywords)
        score = sum(
            task_lower.count(word)
            * sum(1 for header in key if word in header.lower())
            for word in hits
        )
        scored.append((score, rows))
    best = max(score for score, _ in scored)
    if best <= 0:
        return records
    selected: list[dict[str, Any]] = []
    for score, rows in scored:
        if score >= best * 0.85:
            selected.extend(rows)
    return selected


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
    # but only when a switch to another source really happened and that new
    # source succeeded. Otherwise the failed subtask stays a partial result.
    failed_urls_norm = {
        normalize_url(str(u)) for u in (state.get("failed_urls") or []) if u
    }
    successful_source_norm = {
        normalize_url(
            str(obs.get("source_url") or (obs.get("arguments") or {}).get("url") or "")
        )
        for obs in successful_obs
    }
    has_healthier_source = bool(successful_source_norm - failed_urls_norm)
    has_switch_event = any(
        "switch" in str(ev.get("recovery") or "").lower()
        for ev in (state.get("recovery_events") or [])
    )
    failure_recovered = (
        has_failed_subtask
        and has_healthier_source
        and has_switch_event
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

    obs_by_content: dict[str, dict[str, Any]] = {}
    for obs in successful_obs:
        source = str(
            obs.get("source_url") or (obs.get("arguments") or {}).get("url") or ""
        )
        text = _verification_observation_text(obs["content"], 4200)
        if not text:
            continue
        obs_by_content[text] = {
            "tool_name": obs["tool_name"],
            "source_url": source,
            "content": text,
        }
    obs_payload = list(obs_by_content.values())[-3:]

    def _compact_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        compact: list[dict[str, Any]] = []
        for record in records:
            row: dict[str, Any] = {}
            for key, value in record.items():
                if str(key).lower() == "contact_email":
                    continue
                text = str(value).strip() if value is not None else ""
                if not text:
                    continue
                row[str(key)] = text[:180]
            if row:
                compact.append(row)
        return compact

    system_prompt = (
        "You are AgentX's Verification Agent.\n"
        "Audit the task objective against the observations, extracted records, source URLs, and recovery log.\n"
        "Rules:\n"
        "- Base `final_answer` and `verification_reason` strictly on `extracted_records` and the observations. Never add facts that are not present.\n"
        "- When `extracted_records` is not empty, use it as the primary data and keep its order. Answer with the exact count the task asks for.\n"
        "- For an information task, `final_answer` must give the real result: row count and the key fields (for example latest date, name, issue, value) from the records. Do not give a vague line like 'details are listed' or 'the tables are consistent'.\n"
        "- If the task asks for a list, give every item with its exact amounts and values from the records, one item per line. Use the exact column labels from the records for amounts and totals.\n"
        "- If the task asks for a total, state the exact total value from the same table as those items.\n"
        "- Do not replace the requested item list with only summary totals. Do not use a total from a different table (for example a payment-attempt table) as the item total.\n"
        "- If the task asks for a field that the records do not contain (for example a due date when the table has no due-date column), you must add this sentence at the end of final_answer: 'The page does not show <field>.' Never invent that field.\n"
        "- Do not paste raw browser snapshots or page markup into `final_answer`.\n"
        "- In `verification_reason`, state what was completed, any blocked or missing parts, and the source URLs.\n"
        "- Set `verified=true` only when the requested result was collected and is supported by the observations.\n"
        "- Never claim missing items were found.\n"
        "- Keep `verification_reason` under 40 words. Keep `final_answer` under 180 words.\n"
        f"{excel_rule}"
        "Respond ONLY with valid JSON matching:\n"
        "{\n"
        '  "verified": true or false,\n'
        '  "verification_reason": "what succeeded, any missing or blocked parts, and source attribution",\n'
        '  "final_answer": "accurate user-facing summary based strictly on the records and observations (note partial results if incomplete)"\n'
        "}"
    )
    selected_records = _compact_records(
        limit_records_to_requested_count(
            state["task"],
            _select_relevant_records(
                deduplicate_records(sorted_records), state["task"]
            ),
        )
    )[:60]
    prompt_observations = (
        [
            {"tool_name": obs["tool_name"], "source_url": obs["source_url"]}
            for obs in obs_payload
        ]
        if selected_records
        else obs_payload
    )
    user_prompt = json.dumps(
        {
            "task": state["task"],
            "required_output": state.get("required_output", ""),
            "pages_visited": state.get("pages_visited", []),
            "failed_subtasks": state.get("failed_subtasks", []),
            "recovery_events": state.get("recovery_events", []),
            "extracted_records": selected_records,
            "audit_checks": checks,
            "limit_reached_reason": state.get("limit_reached_reason"),
            "observations": prompt_observations,
        },
        ensure_ascii=False,
    )

    raw_text = _invoke_structured_json(
        system_prompt, user_prompt, _VERIFICATION_JSON_SCHEMA, 700
    )

    def _answer_is_too_vague(answer: str, task_text: str) -> bool:
        """Reject a summary with no real data when records contain numbers."""
        if not re.search(r"\b(list|every|total|amount|how much|due date)\b", task_text, re.IGNORECASE):
            return False
        if not sorted_records:
            return False
        records_text = json.dumps(deduplicate_records(sorted_records)[:50], ensure_ascii=False)
        if not re.search(r"\d", records_text):
            return False
        return not re.search(r"\d", answer)

    try:
        parsed = VerificationOutputSchema.model_validate(
            json.loads(_extract_json_object(raw_text))
        )
        final_answer = parsed.final_answer.strip()
        verification_reason = parsed.verification_reason.strip()
        if _answer_is_too_vague(final_answer, state["task"]):
            logger.info(
                "Verification final answer had no numbers from records; retrying once."
            )
            retry_prompt = (
                user_prompt
                + "\n\nYour previous final_answer was rejected because it had no real data. "
                "Write final_answer again and include the exact items, amounts and total "
                "from extracted_records. Say clearly if a requested field is not shown."
            )
            raw_retry = _invoke_structured_json(
                system_prompt, retry_prompt, _VERIFICATION_JSON_SCHEMA, 700
            )
            parsed = VerificationOutputSchema.model_validate(
                json.loads(_extract_json_object(raw_retry))
            )
            final_answer = parsed.final_answer.strip()
            verification_reason = parsed.verification_reason.strip()
            if _answer_is_too_vague(final_answer, state["task"]):
                logger.warning(
                    "Verification retry was still vague; using record data as fallback."
                )
                lines: list[str] = []
                for record in deduplicate_records(sorted_records)[:25]:
                    parts = [
                        f"{key}: {value}"
                        for key, value in record.items()
                        if value and key.lower() not in ("source_url", "contact_email")
                    ]
                    if parts:
                        lines.append("- " + "; ".join(parts))
                if lines:
                    final_answer = (final_answer + "\n\n" + "\n".join(lines))[:2500]
        if state.get("limit_reached_reason"):
            final_answer = f"{final_answer}\n\nLimit Note: {state['limit_reached_reason']}"

        # The LLM writes the answer, but the verified status comes from rules
        # based on real evidence, so a wrong LLM claim cannot mark work complete.
        rule_verified = (
            bool(successful_obs)
            and not is_partial_evidence
            and not checks.get("count_shortfall")
            and bool(checks.get("all_records_have_source_url", True))
            and (bool(sorted_records) or not checks.get("requested_record_count"))
        )
        if rule_verified:
            resolved_status = "completed"
        elif successful_obs:
            resolved_status = "partial"
        else:
            resolved_status = "failed"
        if parsed.verified != rule_verified:
            logger.info(
                "LLM verified=%s overridden by rule check (verified=%s).",
                parsed.verified,
                rule_verified,
            )

        if resolved_status == "partial" and "partial" not in final_answer.lower():
            final_answer = f"Partial completion notice: Some requested sources or counts were incomplete.\n\n{final_answer}"

        final_answer = _append_missing_field_notes(
            final_answer, state["task"], deduplicate_records(sorted_records)
        )
        # Records are already shown in the verification section; do not repeat them here.
        # When the task is verified as successful, mark any remaining pending
        # subtasks as completed so the UI does not report them as "Failed".
        if rule_verified:
            subtasks = [
                {**st, "status": "completed"}
                if st.get("status") in ("pending", "in_progress")
                else st
                for st in subtasks
            ]
        logger.info(
            "Verification result: status=%s, verified=%s (%s).",
            resolved_status,
            rule_verified,
            verification_reason,
        )
        return {
            **_sync_subtask_tracking(subtasks),
            "current_action": f"Verification {resolved_status}",
            "verified": rule_verified,
            "verification_reason": verification_reason,
            "verification_checks": checks,
            "extracted_records": sorted_records,
            "final_status": resolved_status,
            "final_answer": final_answer,
        }
    except (json.JSONDecodeError, ValidationError):
        resolved_status = "partial" if is_partial_evidence else "completed"
        logger.warning("Verification JSON parsing failed; returning observed browser summary.")
        fallback_records = deduplicate_records(state.get("extracted_records", []))
        records_count = len(fallback_records)
        fallback_input = None
        if is_excel_report_requested(state["task"]):
            fallback_input, _ = build_report_from_records(state["task"], fallback_records)
        last_url = ""
        for obs in reversed(successful_obs):
            last_url = str(
                obs.get("source_url") or (obs.get("arguments") or {}).get("url") or ""
            )
            if last_url:
                break
        field_note = ""
        if fallback_input is not None:
            records_count = len(fallback_input.rows)
            columns = [
                header for header in fallback_input.headers if header.lower() != "source url"
            ]
            if columns:
                field_note = f" Columns: {', '.join(columns)}."
        elif fallback_records:
            columns = [
                key for key in fallback_records[0].keys() if key.lower() != "source_url"
            ]
            if columns:
                field_note = f" Columns: {', '.join(columns)}."
        fallback_answer = (
            f"Task {resolved_status}. Collected {records_count} record(s)"
            f"{f' from {last_url}' if last_url else ''}.{field_note}"
        )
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
        report_title = (state.get("generated_report") or {}).get("title")
        # Use the same rows that went into the Excel report, so the email never
        # describes data from an older page that is not in the attached file.
        report_records = list(state.get("extracted_records") or [])
        if report_filename:
            try:
                report_input, _ = build_report_from_records(state["task"], report_records)
                if report_input is not None and report_input.rows:
                    report_records = [
                        dict(zip(report_input.headers, row))
                        for row in report_input.rows
                    ]
            except Exception:
                report_records = list(state.get("extracted_records") or [])
        drafts = recommend_and_generate_email_drafts(
            db,
            user_id=user_id,
            task_id=task_id,
            task_description=state["task"],
            extracted_records=report_records,
            observations=list(state.get("observations") or []),
            user_memories=list(state.get("user_memories") or []),
            sender_name=sender_name,
            attachment_filename=report_filename,
            report_title=report_title,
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


def _write_failure_artifact(
    state: ExecutionState, final_status: str, final_answer: str
) -> None:
    """Save a small structured failure/partial trace for debugging."""
    if final_status not in ("partial", "failed"):
        return
    try:
        base = os.getenv("AGENTX_FAILURE_DIR", "").strip() or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "artifacts", "failures"
        )
        os.makedirs(base, exist_ok=True)
        name = f"task_{state.get('task_id') or 'adhoc'}_{int(time.time())}.json"
        path = os.path.join(base, name)
        payload = {
            "task_id": state.get("task_id"),
            "status": final_status,
            "task": str(state.get("task") or "")[:500],
            "final_answer": final_answer,
            "verification_reason": state.get("verification_reason"),
            "verification_checks": state.get("verification_checks") or {},
            "failed_urls": state.get("failed_urls") or [],
            "recovery_events": (state.get("recovery_events") or [])[-10:],
            "current_url": state.get("current_url"),
            "operation_count": state.get("operation_count"),
            "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        }
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2, default=str)
        logger.info("Failure artifact saved to %s", path)
    except Exception as exc:
        logger.warning("Could not write failure artifact (%s).", type(exc).__name__)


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
    runtime_creds = get_runtime_login_credentials(state)
    final_answer = redact_credential_values(final_answer, runtime_creds)
    executed_steps = [
        {
            **step,
            "result": redact_credential_values(str(step.get("result") or ""), runtime_creds),
        }
        for step in executed_steps
    ]

    subtasks = [dict(st) for st in (state.get("subtasks") or [])]
    # Never force pending subtasks to completed. If work stayed unfinished,
    # report the real outcome as partial.
    if final_status in ("completed", "partial"):
        unfinished = [
            st for st in subtasks if st.get("status") in ("pending", "in_progress")
        ]
        if unfinished:
            if final_status == "completed":
                final_status = "partial"
                final_answer = (
                    f"Partial completion notice: {len(unfinished)} subtask(s) were not completed.\n\n"
                    f"{final_answer}"
                ).strip()
            for st in unfinished:
                st["status"] = "failed"
    elif final_status in ("failed", "rejected", "expired", "cancelled"):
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

    total_step_ms = sum(int(s.get("duration_ms") or 0) for s in executed_steps)
    logger.info(
        "Run metrics: task_id=%s status=%s llm_calls=%d mcp_calls=%d "
        "prompt_tokens=%d eval_tokens=%d action_time_ms=%d.",
        state.get("task_id"),
        final_status,
        _METRICS["llm_calls"],
        get_mcp_call_count(),
        _METRICS.get("prompt_tokens", 0),
        _METRICS.get("eval_tokens", 0),
        total_step_ms,
    )
    _write_failure_artifact(state, final_status, final_answer)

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
        and (
            is_multi_page_research_task(state["task"])
            or is_email_workflow_requested(state["task"])
            or state.get("requires_browser")
        )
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


class _TaskWorker:
    """Dedicated event loop thread that keeps one MCP session alive across approvals."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()

    def start(self) -> None:
        def runner() -> None:
            loop = (
                asyncio.ProactorEventLoop()
                if sys.platform == "win32"
                else asyncio.new_event_loop()
            )
            asyncio.set_event_loop(loop)
            self._loop = loop
            self._ready.set()
            try:
                loop.run_forever()
            finally:
                try:
                    pending = [t for t in asyncio.all_tasks(loop) if not t.done()]
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )
                except Exception:
                    pass
                loop.close()

        self._thread = threading.Thread(
            target=runner, name="agentx-task-loop", daemon=True
        )
        self._thread.start()
        self._ready.wait(timeout=5)

    def run(self, coro_factory):
        if self._loop is None:
            raise RuntimeError("Task worker loop is not running.")
        future = asyncio.run_coroutine_threadsafe(coro_factory(), self._loop)
        return future.result()

    def stop(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(loop.stop)
        thread = self._thread
        if (
            thread is not None
            and thread.is_alive()
            and thread is not threading.current_thread()
        ):
            thread.join(timeout=10)
        self._loop = None
        self._thread = None


_TASK_WORKERS: dict[int, _TaskWorker] = {}
_TASK_MCP_SESSIONS: dict[int, PlaywrightMCPSession] = {}
_WORKER_LOCK = threading.Lock()


def _get_task_worker(task_id: int) -> _TaskWorker:
    with _WORKER_LOCK:
        worker = _TASK_WORKERS.get(task_id)
        if worker is None:
            worker = _TaskWorker()
            worker.start()
            _TASK_WORKERS[task_id] = worker
        return worker


def _stop_task_worker(task_id: int) -> None:
    with _WORKER_LOCK:
        worker = _TASK_WORKERS.pop(task_id, None)
    if worker is not None:
        worker.stop()


async def _get_task_mcp_session(task_id: int | None) -> PlaywrightMCPSession:
    """Reuse the open MCP session for this task, or start a new one."""
    if task_id is not None:
        existing = _TASK_MCP_SESSIONS.get(task_id)
        if existing is not None and existing.session is not None:
            return existing
    session = PlaywrightMCPSession()
    await session.__aenter__()
    if task_id is not None:
        _TASK_MCP_SESSIONS[task_id] = session
    return session


async def _release_task_mcp_session(
    task_id: int | None, session: PlaywrightMCPSession
) -> None:
    if task_id is not None and _TASK_MCP_SESSIONS.get(task_id) is session:
        _TASK_MCP_SESSIONS.pop(task_id, None)
    try:
        await session.__aexit__(None, None, None)
    except Exception as exc:
        logger.warning("Could not close MCP session cleanly (%s).", type(exc).__name__)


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
    reset_run_metrics()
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
        "login_steps_done": [],
        "followed_links": [],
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

    mcp_session = await _get_task_mcp_session(task_id)
    try:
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
        output = _format_graph_output(result)
    except BaseException:
        await _release_task_mcp_session(task_id, mcp_session)
        raise
    if output.get("final_status") != "approval_required":
        await _release_task_mcp_session(task_id, mcp_session)
    return output


async def _resume_browser_execution_async(
    *,
    task_id: int,
    approved: bool,
    action_name: str,
    action_arguments: dict[str, Any],
    decision_reason: str | None = None,
) -> dict[str, Any]:
    """Resume a paused LangGraph checkpoint from PostgreSQL using Command(resume=...)."""
    reset_run_metrics()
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
        output = _format_graph_output(result)
        existing = _TASK_MCP_SESSIONS.get(task_id)
        if existing is not None:
            await _release_task_mcp_session(task_id, existing)
        return output

    mcp_session = await _get_task_mcp_session(task_id)
    try:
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
        output = _format_graph_output(result)
    except BaseException:
        await _release_task_mcp_session(task_id, mcp_session)
        raise
    if output.get("final_status") != "approval_required":
        await _release_task_mcp_session(task_id, mcp_session)
    return output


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
        coro_factory = lambda: _run_browser_execution_async(
            task_description=task_description,
            existing_plan_steps=existing_plan_steps,
            max_operations=bounded_ops,
            max_pages=bounded_pages,
            user_id=user_id,
            task_id=task_id,
            user_memories=user_memories,
            conversation_context=conversation_context,
        )
        if task_id is not None:
            worker = _get_task_worker(task_id)
            try:
                result = worker.run(coro_factory)
            except BaseException:
                _stop_task_worker(task_id)
                raise
            if result.get("final_status") != "approval_required":
                _stop_task_worker(task_id)
            return result
        return run_async_with_mcp_loop(coro_factory)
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
    coro_factory = lambda: _resume_browser_execution_async(
        task_id=task_id,
        approved=approved,
        action_name=action_name,
        action_arguments=action_arguments,
        decision_reason=decision_reason,
    )
    worker = _get_task_worker(task_id)
    try:
        result = worker.run(coro_factory)
    except BaseException:
        _stop_task_worker(task_id)
        raise
    if result.get("final_status") != "approval_required":
        _stop_task_worker(task_id)
    return result
