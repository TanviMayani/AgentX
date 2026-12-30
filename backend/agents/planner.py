"""
LangGraph task planning agent powered by local Ollama (Qwen 2.5 7B).

Graph structure:
    START -> understand_task -> generate_plan -> END

Phase 10 adds dynamic subtask decomposition (required output, subtask
dependencies, browser/Excel/approval flags), memory priority rules, and
bounded replanning support.
"""

import hashlib
import json
import logging
import os
import re
from typing import Any, TypedDict

import httpx
from dotenv import load_dotenv
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from langgraph.graph import END, START, StateGraph
from pydantic import BaseModel, Field, ValidationError

load_dotenv()

logger = logging.getLogger("google-login-api.agent")

OLLAMA_BASE_URL = os.getenv("OLLAMA_BASE_URL", "").strip()
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "").strip()

APPROVAL_HINT_RE = re.compile(
    r"\b(submit|send\s+email|login|log\s+in|sign\s+in|purchase|buy|pay|delete|publish|click)\b",
    re.IGNORECASE,
)
BROWSER_HINT_RE = re.compile(
    r"(https?://|\b(?:open|visit|browse|search|research|website|page|webpage|link|find|scrape|collect)\b)",
    re.IGNORECASE,
)
EXCEL_HINT_RE = re.compile(r"\b(excel|xlsx|spreadsheet|workbook)\b", re.IGNORECASE)


class PlanStepSchema(BaseModel):
    """Schema for a single subtask in a decomposed task plan."""

    step_number: int = Field(ge=1)
    description: str = Field(min_length=1)
    depends_on: list[int] = Field(default_factory=list)
    requires_browser: bool = False
    requires_excel: bool = False
    requires_approval: bool = False


class StructuredPlanSchema(BaseModel):
    """Schema for the complete decomposed plan returned by the LLM."""

    goal_summary: str = Field(min_length=1)
    required_output: str = Field(default="Verified summary of results")
    requires_browser: bool = False
    requires_excel: bool = False
    requires_approval: bool = False
    steps: list[PlanStepSchema] = Field(min_length=1)


class ReplanOutputSchema(BaseModel):
    """Schema returned by Qwen 2.5 7B when revising failed pending subtasks."""

    reason: str = Field(min_length=1)
    alternative_urls: list[str] = Field(default_factory=list)
    revised_steps: list[PlanStepSchema] = Field(default_factory=list)


class AgentState(TypedDict):
    """Shared state passed between LangGraph nodes."""

    task: str
    task_summary: str
    required_output: str
    requires_browser: bool
    requires_excel: bool
    requires_approval: bool
    user_memories: list[dict[str, Any]]
    conversation_context: list[dict[str, str]]
    plan_steps: list[dict[str, Any]]
    subtasks: list[dict[str, Any]]
    raw_response: str


def ensure_ollama_config() -> tuple[str, str]:
    """Verify Ollama configuration is loaded from backend/.env."""
    base_url = os.getenv("OLLAMA_BASE_URL", "").strip() or OLLAMA_BASE_URL
    model_name = os.getenv("OLLAMA_MODEL", "").strip() or OLLAMA_MODEL

    if not base_url:
        raise RuntimeError(
            "OLLAMA_BASE_URL is not set. Add it to backend/.env before running the planner."
        )
    if not model_name:
        raise RuntimeError(
            "OLLAMA_MODEL is not set. Add it to backend/.env before running the planner."
        )
    return base_url.rstrip("/"), model_name


_PLAN_STEP_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "step_number": {"type": "integer"},
        "description": {"type": "string"},
        "depends_on": {"type": "array", "items": {"type": "integer"}},
        "requires_browser": {"type": "boolean"},
        "requires_excel": {"type": "boolean"},
        "requires_approval": {"type": "boolean"},
    },
    "required": ["step_number", "description"],
}

_PLAN_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "goal_summary": {"type": "string"},
        "required_output": {"type": "string"},
        "requires_browser": {"type": "boolean"},
        "requires_excel": {"type": "boolean"},
        "requires_approval": {"type": "boolean"},
        "steps": {"type": "array", "items": _PLAN_STEP_JSON_SCHEMA},
    },
    "required": ["goal_summary", "required_output", "steps"],
}

_REPLAN_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "reason": {"type": "string"},
        "alternative_urls": {"type": "array", "items": {"type": "string"}},
        "revised_steps": {"type": "array", "items": _PLAN_STEP_JSON_SCHEMA},
    },
    "required": ["reason", "alternative_urls", "revised_steps"],
}


def _invoke_structured_json(
    system_prompt: str,
    user_prompt: str,
    schema: dict[str, Any],
    max_tokens: int = 700,
) -> str:
    """Call Ollama with a JSON schema so the planner reply is always valid JSON."""
    base_url, model_name = ensure_ollama_config()
    payload = {
        "model": model_name,
        "stream": False,
        "format": schema,
        "options": {
            "temperature": 0.2,
            "num_predict": max_tokens,
            "num_ctx": 4096,
        },
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    with httpx.Client(timeout=180.0) as client:
        resp = client.post(f"{base_url}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()
    return str((data.get("message") or {}).get("content") or "")


def _strip_code_fences(text: str) -> str:
    """Remove optional Markdown code fences around JSON output."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _infer_step_flags(description: str) -> tuple[bool, bool, bool]:
    """Infer sensible browser/excel/approval flags when a fallback parser is used."""
    req_excel = bool(EXCEL_HINT_RE.search(description))
    req_approval = bool(APPROVAL_HINT_RE.search(description))
    req_browser = bool(BROWSER_HINT_RE.search(description)) and not req_excel
    return req_browser, req_excel, req_approval


def normalize_subtasks(raw_steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Ensure a list of step dictionaries has consistent sequential numbering,
    subtask IDs, valid acyclic `depends_on` references, and default status fields.
    """
    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_steps, start=1):
        desc = " ".join(str(raw.get("description") or "").split()).strip()
        if not desc:
            continue
        inf_browser, inf_excel, inf_approval = _infer_step_flags(desc)
        raw_deps = raw.get("depends_on")
        if isinstance(raw_deps, list):
            deps = [
                int(dep)
                for dep in raw_deps
                if isinstance(dep, (int, float)) and 1 <= int(dep) < index
            ]
        else:
            deps = [index - 1] if index > 1 else []

        status = str(raw.get("status") or "pending").strip().lower()
        if status not in {
            "pending",
            "in_progress",
            "completed",
            "failed",
            "skipped",
            "approval_required",
        }:
            status = "pending"

        normalized.append(
            {
                "subtask_id": raw.get("subtask_id") or f"subtask_{index}",
                "step_number": index,
                "description": desc,
                "depends_on": deps,
                "requires_browser": bool(
                    raw.get("requires_browser", inf_browser)
                ),
                "requires_excel": bool(raw.get("requires_excel", inf_excel)),
                "requires_approval": bool(
                    raw.get("requires_approval", inf_approval)
                ),
                "status": status,
                "result": raw.get("result") or "",
            }
        )
    return normalized


def _parse_plan_response(
    raw_text: str,
    fallback_summary: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """
    Parse LLM output into decomposed plan metadata and ordered subtasks.

    First validates strict JSON against `StructuredPlanSchema`; falls back cleanly
    if the model returns numbered text lines.
    """
    cleaned = _strip_code_fences(raw_text)

    try:
        data = json.loads(cleaned)
        parsed = StructuredPlanSchema.model_validate(data)
        raw_steps = [
            {
                "step_number": idx,
                "description": step.description.strip(),
                "depends_on": step.depends_on,
                "requires_browser": step.requires_browser,
                "requires_excel": step.requires_excel,
                "requires_approval": step.requires_approval,
                "status": "pending",
            }
            for idx, step in enumerate(parsed.steps, start=1)
            if step.description.strip()
        ]
        subtasks = normalize_subtasks(raw_steps)
        if subtasks:
            meta = {
                "goal_summary": parsed.goal_summary.strip(),
                "required_output": parsed.required_output.strip(),
                "requires_browser": bool(
                    parsed.requires_browser
                    or any(s["requires_browser"] for s in subtasks)
                ),
                "requires_excel": bool(
                    parsed.requires_excel
                    or any(s["requires_excel"] for s in subtasks)
                ),
                "requires_approval": bool(
                    parsed.requires_approval
                    or any(s["requires_approval"] for s in subtasks)
                ),
            }
            return meta, subtasks
    except (json.JSONDecodeError, ValidationError):
        pass

    extracted_raw: list[dict[str, Any]] = []
    for line in raw_text.splitlines():
        match = re.match(r"^\s*(?:[-*]|\d+[.)])\s+(.+?)\s*$", line)
        if match:
            description = match.group(1).strip()
            if description:
                extracted_raw.append({"description": description})

    subtasks = normalize_subtasks(extracted_raw)
    if not subtasks:
        raise ValueError("Model response did not contain structured plan steps.")

    meta = {
        "goal_summary": fallback_summary,
        "required_output": (
            "Formatted Excel (.xlsx) report and summary"
            if EXCEL_HINT_RE.search(fallback_summary)
            else "Verified summary of findings"
        ),
        "requires_browser": any(s["requires_browser"] for s in subtasks)
        or bool(BROWSER_HINT_RE.search(fallback_summary)),
        "requires_excel": any(s["requires_excel"] for s in subtasks)
        or bool(EXCEL_HINT_RE.search(fallback_summary)),
        "requires_approval": any(s["requires_approval"] for s in subtasks)
        or bool(APPROVAL_HINT_RE.search(fallback_summary)),
    }
    return meta, subtasks


PLAN_CACHE_LIMIT = 32
_PLAN_CACHE: dict[str, dict[str, Any]] = {}


def _plan_cache_key(state: AgentState) -> str:
    raw = json.dumps(
        {
            "task": state.get("task_summary") or state.get("task") or "",
            "user_memories": state.get("user_memories") or [],
            "conversation_context": state.get("conversation_context") or [],
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def understand_task(state: AgentState) -> dict[str, Any]:
    """Node 1: Validate and normalize the user's task description."""
    raw_task = state.get("task", "")
    normalized_task = " ".join(raw_task.split()).strip()
    if not normalized_task:
        raise ValueError("Task description cannot be empty.")

    logger.info("Task understanding completed (length=%d chars).", len(normalized_task))
    return {
        "task": normalized_task,
        "task_summary": normalized_task,
        "required_output": (
            "Formatted Excel (.xlsx) report"
            if EXCEL_HINT_RE.search(normalized_task)
            else "Verified task summary"
        ),
        "requires_browser": bool(BROWSER_HINT_RE.search(normalized_task)),
        "requires_excel": bool(EXCEL_HINT_RE.search(normalized_task)),
        "requires_approval": bool(APPROVAL_HINT_RE.search(normalized_task)),
    }


def generate_plan(state: AgentState) -> dict[str, Any]:
    """Node 2: Use local Ollama (Qwen 2.5 7B) to decompose the task into ordered subtasks."""
    base_url, model_name = ensure_ollama_config()
    task_text = state["task_summary"]

    logger.info("Planner started using model '%s'.", model_name)

    cache_key = _plan_cache_key(state)
    cached = _PLAN_CACHE.get(cache_key)
    if cached is not None:
        logger.info("Planner cache hit; reusing previous plan.")
        return json.loads(json.dumps(cached))

    system_prompt = (
        "You are AgentX Planner, a senior autonomous research planner.\n"
        "Analyze the user's task and decompose it into clear, ordered, actionable subtasks.\n"
        "Respond ONLY with valid JSON matching this exact structure:\n"
        "{\n"
        '  "goal_summary": "concise summary of the objective",\n'
        '  "required_output": "what output the user expects (e.g., page explanation, comparison summary, Excel report)",\n'
        '  "requires_browser": true or false,\n'
        '  "requires_excel": true or false,\n'
        '  "requires_approval": true or false,\n'
        '  "steps": [\n'
        "    {\n"
        '      "step_number": 1,\n'
        '      "description": "specific action step",\n'
        '      "depends_on": [],\n'
        '      "requires_browser": true or false,\n'
        '      "requires_excel": false,\n'
        '      "requires_approval": false\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "Rules:\n"
        "- Generate steps that match the complexity of THIS task (3 to 9 steps).\n"
        "- Write each step description as one short, concrete action that starts with a verb.\n"
        "- FOLLOW THE USER'S EXACT WORDS. Use the page, menu, table and option names the user wrote. "
        "If the user names a page or table (for example 'dashboard' and 'pending assignments table'), "
        "the plan must open exactly that page and extract exactly that table. NEVER replace it with a different "
        "menu item, page or option that the user did not mention.\n"
        "- Do not add exploration steps for pages the user did not ask for.\n"
        "- Keep the user's exact requested count and output format in `required_output` (for example, 'Top 3 highest-paying medical jobs and an Excel report').\n"
        "- Set `requires_excel=true` and include one report step with `requires_excel=true` only when the task asks for an Excel file, spreadsheet, or report output.\n"
        "- For research tasks include source identification, navigation/inspection, extraction/deduplication, count/completeness check, report generation (if requested), verification, and completion summary.\n"
        "- Order dependencies logically using `depends_on` step numbers (must refer only to earlier step numbers).\n"
        "- Set `requires_approval=true` ONLY for steps that click elements, submit forms, log in, send emails, purchase, or delete data.\n"
        "- Do not add steps for actions the user did not ask for (such as sending email or logging in).\n"
        "- If the task involves logging into a website, do NOT generate email draft steps. Login credential fields (username, email, password) are NOT email recipients. Only generate email steps if the task explicitly asks to send, compose, or forward an email to a person.\n"
        "- If `saved_user_preferences_context` or `recent_conversation_context` is provided, apply relevant preferences when helpful, "
        "but ALWAYS prioritize the user's current task instructions over older memories and NEVER bypass security or approval rules."
    )

    user_memories = state.get("user_memories") or []
    conv_context = state.get("conversation_context") or []
    if user_memories or conv_context:
        user_prompt = json.dumps(
            {
                "current_task_instruction": task_text,
                "priority_rule": "Latest user task overrides older memories if they conflict.",
                "saved_user_preferences_context": [
                    f"[{m.get('category', 'General')}] {m.get('memory', '')}"
                    for m in user_memories
                ],
                "recent_conversation_context": conv_context,
            },
            ensure_ascii=False,
        )
    else:
        user_prompt = f"Decompose and plan this task step by step:\n{task_text}"

    raw_content = _invoke_structured_json(
        system_prompt, user_prompt, _PLAN_JSON_SCHEMA, 900
    )
    logger.info("Ollama response received (length=%d chars).", len(raw_content))

    meta, subtasks = _parse_plan_response(raw_content, task_text)
    plan_steps = [
        {
            "step_number": st["step_number"],
            "description": st["description"],
            "depends_on": st["depends_on"],
            "requires_browser": st["requires_browser"],
            "requires_excel": st["requires_excel"],
            "requires_approval": st["requires_approval"],
        }
        for st in subtasks
    ]
    logger.info(
        "Plan generated with %d decomposed subtasks (browser=%s, excel=%s, approval=%s).",
        len(subtasks),
        meta["requires_browser"],
        meta["requires_excel"],
        meta["requires_approval"],
    )

    result_state = {
        "task_summary": meta["goal_summary"],
        "required_output": meta["required_output"],
        "requires_browser": meta["requires_browser"],
        "requires_excel": meta["requires_excel"],
        "requires_approval": meta["requires_approval"],
        "plan_steps": plan_steps,
        "subtasks": subtasks,
        "raw_response": raw_content,
    }
    if len(_PLAN_CACHE) >= PLAN_CACHE_LIMIT:
        _PLAN_CACHE.pop(next(iter(_PLAN_CACHE)))
    _PLAN_CACHE[cache_key] = result_state
    return result_state


def replan_execution_plan(
    *,
    task_description: str,
    completed_subtasks: list[dict[str, Any]],
    failed_subtasks: list[dict[str, Any]],
    visited_urls: list[str],
    failure_reason: str,
    candidate_urls: list[str] | None = None,
) -> dict[str, Any]:
    """
    Bounded replanner called when a primary site/subtask fails.

    Preserves all completed subtasks & collected work, and asks Qwen 2.5 7B to
    suggest alternative safe URLs and revised remaining subtasks.
    """
    base_url, model_name = ensure_ollama_config()

    system_prompt = (
        "You are AgentX's Adaptive Replanner.\n"
        "A subtask or website failed during execution. Revise ONLY the remaining work without repeating completed steps.\n"
        "Keep the original task objective, requested count, and output format.\n"
        "Respond ONLY with valid JSON matching:\n"
        "{\n"
        '  "reason": "short explanation of the revised approach",\n'
        '  "alternative_urls": ["https://..."],\n'
        '  "revised_steps": [\n'
        '    {"step_number": 1, "description": "next recovery step", "depends_on": [], "requires_browser": true, "requires_excel": false, "requires_approval": false}\n'
        "  ]\n"
        "}\n"
        "Rules:\n"
        "- Do NOT repeat URLs already listed in `visited_urls`.\n"
        "- Propose only real public https/http URLs if an alternative website is appropriate, or [] if none is obvious.\n"
        "- If a source was blocked, prefer another public source that shows the same type of data.\n"
        "- Do not add extra actions the user did not ask for.\n"
        "- NEVER propose shell execution, bypassing approvals, or inventing facts."
    )

    user_prompt = json.dumps(
        {
            "task": task_description,
            "completed_subtasks": [s.get("description", "") for s in completed_subtasks],
            "failed_subtasks": [
                {"description": s.get("description", ""), "reason": s.get("result", "")}
                for s in failed_subtasks
            ],
            "visited_urls": visited_urls,
            "remaining_candidate_urls": candidate_urls or [],
            "failure_reason": failure_reason,
        },
        ensure_ascii=False,
    )

    try:
        raw = _invoke_structured_json(
            system_prompt, user_prompt, _REPLAN_JSON_SCHEMA, 600
        )
        parsed = ReplanOutputSchema.model_validate(json.loads(_strip_code_fences(raw)))
        revised = normalize_subtasks(
            [s.model_dump() for s in parsed.revised_steps]
        )
        return {
            "reason": parsed.reason.strip(),
            "alternative_urls": [u.strip() for u in parsed.alternative_urls if u.strip()],
            "revised_steps": revised,
        }
    except Exception as exc:
        logger.warning("Replan output fallback used (%s).", type(exc).__name__)
        return {
            "reason": f"Adjusted remaining steps after failure: {failure_reason}",
            "alternative_urls": [],
            "revised_steps": normalize_subtasks(
                [
                    {
                        "description": "Proceed with any remaining safe sources or finalize verified partial results",
                        "requires_browser": bool(candidate_urls),
                        "requires_excel": bool(EXCEL_HINT_RE.search(task_description)),
                    }
                ]
            ),
        }


def build_planner_graph():
    """Build and compile the LangGraph planning workflow."""
    graph = StateGraph(AgentState)
    graph.add_node("understand_task", understand_task)
    graph.add_node("generate_plan", generate_plan)
    graph.add_edge(START, "understand_task")
    graph.add_edge("understand_task", "generate_plan")
    graph.add_edge("generate_plan", END)
    return graph.compile()


planner_graph = build_planner_graph()


def run_task_planner(
    task_description: str,
    *,
    user_memories: list[dict[str, Any]] | None = None,
    conversation_context: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Execute the LangGraph planning workflow for a task description."""
    initial_state: AgentState = {
        "task": task_description,
        "task_summary": "",
        "required_output": "",
        "requires_browser": False,
        "requires_excel": False,
        "requires_approval": False,
        "user_memories": user_memories or [],
        "conversation_context": conversation_context or [],
        "plan_steps": [],
        "subtasks": [],
        "raw_response": "",
    }
    return planner_graph.invoke(initial_state)
