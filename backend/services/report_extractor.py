"""
Structured report extractor for AgentX (Phases 5 & 8).

Converts real browser observations and multi-page extracted research records into
validated tabular JSON ready for the Excel report generator.
Never invents facts missing from the browser observations, preserves missing
values as empty strings, deduplicates rows, and includes Source URLs.
"""

import json
import logging
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from pydantic import BaseModel, Field, ValidationError

from agents.planner import ensure_ollama_config
from services.excel_service import ExcelReportInput, MAX_COLUMNS, MAX_ROWS
from services.research_helper import deduplicate_records

logger = logging.getLogger("google-login-api.report-extractor")

EXCEL_REQUEST_RE = re.compile(
    r"\b(excel|xlsx|spreadsheet|workbook|reports?)\b",
    re.IGNORECASE,
)


class ExtractedReportSchema(BaseModel):
    """Structured JSON schema returned by Qwen 2.5 7B for report extraction."""

    has_sufficient_data: bool
    insufficient_reason: str | None = None
    report_title: str = Field(default="AgentX Report")
    sheet_name: str = Field(default="Extracted Data")
    headers: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)


def is_excel_report_requested(task_description: str) -> bool:
    """Return True when the user's task explicitly asks for an Excel report."""
    return bool(EXCEL_REQUEST_RE.search(task_description or ""))


def _strip_code_fences(text: str) -> str:
    """Remove optional Markdown code fences from LLM JSON responses."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def _format_header_label(raw_key: str) -> str:
    """Convert snake_case keys like `source_url` into clean Excel header labels."""
    if raw_key.lower() == "source_url":
        return "Source URL"
    return raw_key.replace("_", " ").strip().title()


def build_report_from_records(
    task_description: str,
    records: list[dict[str, Any]],
) -> tuple[ExcelReportInput | None, str | None]:
    """
    Build a validated ExcelReportInput directly from deduplicated research records.

    Generates columns dynamically from the extracted keys, guarantees `Source URL`
    is included, preserves missing values as "", and prevents duplicate rows.
    """
    cleaned = deduplicate_records(records)
    if not cleaned:
        return None, "No non-empty extracted records were available for the Excel report."

    ordered_keys: list[str] = []
    for rec in cleaned:
        for key in rec.keys():
            if key not in ordered_keys and key.lower() != "source_url":
                ordered_keys.append(key)

    # Reserve the final column for Source URL so every row is traceable.
    ordered_keys = ordered_keys[: max(1, MAX_COLUMNS - 1)]
    if any("source_url" in rec or "Source URL" in rec for rec in cleaned):
        source_key = (
            "source_url"
            if any("source_url" in rec for rec in cleaned)
            else "Source URL"
        )
        ordered_keys.append(source_key)

    headers = [_format_header_label(k) for k in ordered_keys]
    rows: list[list[Any]] = []
    for rec in cleaned[:MAX_ROWS]:
        rows.append([rec.get(k, "") for k in ordered_keys])

    title = " ".join((task_description or "AgentX Research Report").split()).strip()[:180]
    try:
        excel_input = ExcelReportInput(
            title=title or "AgentX Research Report",
            sheet_name="Research Results",
            headers=headers,
            rows=rows,
        )
        return excel_input, None
    except ValidationError:
        return None, "Extracted research records could not be validated for Excel output."


def extract_structured_report_data(
    task_description: str,
    observations: list[dict[str, Any]],
    collected_records: list[dict[str, Any]] | None = None,
) -> tuple[ExcelReportInput | None, str | None]:
    """
    Extract structured tabular rows and columns from collected research records
    or verified browser observations.

    Returns (ExcelReportInput, None) when sufficient data exists, or
    (None, reason) when observations do not contain enough real information.
    """
    if collected_records:
        report_from_recs, rec_err = build_report_from_records(
            task_description,
            collected_records,
        )
        if report_from_recs is not None:
            logger.info(
                "Built Excel report directly from %d deduplicated research record(s).",
                len(report_from_recs.rows),
            )
            return report_from_recs, None
        logger.info("Falling back to observation-level report extraction: %s", rec_err)

    useful_observations = [
        {
            "tool_name": obs.get("tool_name", "browser"),
            "arguments": obs.get("arguments") or {},
            "source_url": obs.get("source_url") or (obs.get("arguments") or {}).get("url") or "",
            "content": (obs.get("content") or "")[:3500],
        }
        for obs in observations
        if obs.get("success", True) and (obs.get("content") or "").strip()
    ]

    if not useful_observations:
        return (
            None,
            "No useful browser observations were available to extract report data.",
        )

    base_url, model_name = ensure_ollama_config()
    llm = ChatOllama(
        model=model_name,
        base_url=base_url,
        temperature=0.1,
        format="json",
    )

    system_prompt = (
        "You are AgentX's structured data extractor.\n"
        "Convert ONLY the facts explicitly observed in the browser output into a clean table for an Excel report.\n"
        "STRICT RULES:\n"
        "- NEVER invent, guess, or fabricate URLs, dates, companies, numbers, or descriptions not present in the observations.\n"
        "- If a field is missing on a page, leave it as \"\" instead of guessing.\n"
        "- Always include a 'Source URL' column tracing each row back to its source URL when available.\n"
        "- Keep the same row order as `collected_records` when records are provided.\n"
        "- Avoid duplicate rows.\n"
        "- If the observations are empty, errors, or lack meaningful website content, set has_sufficient_data=false and explain why.\n"
        f"- Keep columns <= {MAX_COLUMNS} and rows <= {MAX_ROWS}.\n"
        "- Every row must have the exact same number of values as headers.\n\n"
        "Respond ONLY with valid JSON matching:\n"
        "{\n"
        '  "has_sufficient_data": true or false,\n'
        '  "insufficient_reason": "reason if false, otherwise null",\n'
        '  "report_title": "concise report title",\n'
        '  "sheet_name": "short worksheet name",\n'
        '  "headers": ["Column 1", "Column 2", "Source URL"],\n'
        '  "rows": [["val 1", "val 2", "https://..."]]\n'
        "}"
    )

    user_prompt = json.dumps(
        {
            "task": task_description,
            "browser_observations": useful_observations,
        },
        ensure_ascii=False,
    )

    logger.info("Extracting structured Excel report data using '%s'.", model_name)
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
        parsed = ExtractedReportSchema.model_validate(
            json.loads(_strip_code_fences(raw_text))
        )
    except (json.JSONDecodeError, ValidationError) as exc:
        logger.warning("Structured report extraction parsing failed (%s).", type(exc).__name__)
        fallback_recs = [
            {
                "Tool Used": obs["tool_name"],
                "Observed Information": " ".join(obs["content"].split())[:600],
                "source_url": obs["source_url"],
            }
            for obs in useful_observations
            if obs.get("content", "").strip()
        ]
        fb_report, _ = build_report_from_records(task_description, fallback_recs)
        if fb_report is not None:
            return fb_report, None
        return (
            None,
            "Could not extract valid structured tabular data from the browser observations.",
        )

    if not parsed.has_sufficient_data:
        fallback_recs = [
            {
                "Tool Used": obs["tool_name"],
                "Observed Information": " ".join(obs["content"].split())[:600],
                "source_url": obs["source_url"],
            }
            for obs in useful_observations
            if len(obs.get("content", "").strip()) >= 80 and obs.get("source_url")
        ]
        if fallback_recs and not parsed.insufficient_reason:
            fb_report, _ = build_report_from_records(task_description, fallback_recs)
            if fb_report is not None:
                return fb_report, None
        reason = (
            parsed.insufficient_reason
            or "Browser observations did not contain enough information for an Excel report."
        )
        logger.info("Skipping Excel report generation: %s", reason)
        return None, reason

    # Deduplicate LLM-returned rows while preserving order.
    seen_rows: set[str] = set()
    unique_rows: list[list[Any]] = []
    for row in parsed.rows:
        sig = json.dumps([str(c).strip().lower() for c in row], ensure_ascii=False)
        if sig not in seen_rows:
            seen_rows.add(sig)
            unique_rows.append(row)

    try:
        excel_input = ExcelReportInput(
            title=parsed.report_title,
            sheet_name=parsed.sheet_name,
            headers=parsed.headers,
            rows=unique_rows,
        )
    except ValidationError as exc:
        logger.warning("Extracted Excel payload failed validation (%s).", type(exc).__name__)
        return (
            None,
            "Extracted report data was incomplete or empty; no Excel report was created.",
        )

    logger.info(
        "Validated extracted report structure (%d columns, %d rows).",
        len(excel_input.headers),
        len(excel_input.rows),
    )
    return excel_input, None
