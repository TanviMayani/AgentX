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

import httpx
from pydantic import BaseModel, Field, ValidationError

from agents.planner import ensure_ollama_config
from services.excel_service import (
    ExcelReportInput,
    MAX_COLUMNS,
    MAX_ROWS,
    sanitize_sheet_name,
)
from services.research_helper import (
    deduplicate_records,
    extract_urls_from_text,
    limit_records_to_requested_count,
    normalize_url,
)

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


URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
TITLE_ACTION_RE = re.compile(
    r"\b(extract|collect|get|fetch|list|find|show|prepare|create|generate|download|search|open|check|browse|scrape|read)\b",
    re.IGNORECASE,
)
TITLE_REPORT_TAIL_RE = re.compile(
    r"\b(?:and\s+)?(?:make|create|generate|prepare|save|export|download)\b[^.\n]*?"
    r"\b(excel|xlsx|spreadsheet|report|file|sheet)\b[^.\n]*$",
    re.IGNORECASE,
)
TITLE_TAIL_RE = re.compile(
    r"\b(and\s+)?(make|create|generate|prepare|save|export|download)?\s*"
    r"(an?\s+)?(excel|xlsx|spreadsheet|workbook)?\s*(file|report|sheet)?\s*[.!?]*\s*$",
    re.IGNORECASE,
)
TITLE_KEEP_LOWER = {"a", "an", "the", "and", "or", "of", "in", "on", "for", "to", "at", "by"}


def _title_case(text: str) -> str:
    words: list[str] = []
    for index, word in enumerate(text.split()):
        parts = []
        for part in word.split("-"):
            if not part:
                continue
            if index > 0 and part.lower() in TITLE_KEEP_LOWER:
                parts.append(part.lower())
            else:
                parts.append(part[:1].upper() + part[1:].lower())
        words.append("-".join(parts))
    return " ".join(w for w in words if w)


def clean_report_title(task_description: str, fallback: str = "AgentX Report") -> str:
    """Build a short, client-friendly report title from the raw task text."""
    text = URL_RE.sub(" ", task_description or "").replace("[REDACTED]", " ")
    text = re.sub(r"\bgo\s+to\s*,?\s*", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+,|,\s*,", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    clause = ""
    for sentence in reversed(sentences):
        match = TITLE_ACTION_RE.search(sentence)
        if match:
            clause = sentence[match.end():].strip(" :;-,")
            break
    if not clause:
        clause = sentences[-1] if sentences else text
    clause = clause.strip(" .,:;-")
    clause = TITLE_REPORT_TAIL_RE.sub("", clause).strip(" .,:;-")
    clause = TITLE_TAIL_RE.sub("", clause).strip(" .,:;-")
    clause = re.sub(
        r"^(?:for|of|about|on|from|my|the|all|me|our)\s+", "", clause, flags=re.IGNORECASE
    ).strip()
    clause = re.sub(r"\s+", " ", clause).strip()
    if not clause or len(clause) < 3:
        return fallback
    title = _title_case(clause[:90].strip())
    if "report" not in title.lower():
        title = f"{title} Report"
    suffix = _period_suffix(task_description)
    if suffix and suffix.lower() not in title.lower():
        title = f"{title} - {suffix}"
    return title[:120]


PERIOD_TITLE_RE = re.compile(
    r"\b(sem(?:ester)?|yr|year|month)\s*\.?\s*[-#:]?\s*(\d{1,2})\b"
    r"|\b(\d{1,2})(?:st|nd|rd|th)?\s+(sem(?:ester)?|yr|year|month)\b",
    re.IGNORECASE,
)
PERIOD_LABELS = {"sem": "Semester", "semester": "Semester", "yr": "Year", "year": "Year", "month": "Month"}


def _period_suffix(task_description: str) -> str:
    """Return a short period label like 'Semester 6' when the task asks for one."""
    match = PERIOD_TITLE_RE.search(task_description or "")
    if not match:
        return ""
    if match.group(1):
        word, number = match.group(1), match.group(2)
    else:
        number, word = match.group(3), match.group(4)
    return f"{PERIOD_LABELS[word.lower()]} {number}"


def _clean_sheet_name(title: str) -> str:
    base = re.sub(r"\s+report$", "", title.strip(), flags=re.IGNORECASE) or title
    try:
        return sanitize_sheet_name(base)
    except Exception:
        return sanitize_sheet_name(title)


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


REPORT_TASK_STOPWORDS = {
    "extract", "make", "excel", "file", "report", "open", "page", "click",
    "after", "login", "with", "from", "this", "that", "your", "then", "into",
    "have", "will", "should", "using", "about", "more", "details", "info",
    "information", "data", "role", "username", "password", "user", "give",
    "send", "create", "save", "google", "email", "mail", "college", "website", "site",
    "student", "redacted", "https", "http",
}


def _task_keywords(task_description: str) -> set[str]:
    text = task_description or ""
    words = re.findall(r"[a-z]{4,}", text.lower())
    # Website host words (for example 'ppsu' from erp.ppsu.ac.in) are not table
    # keywords; they appear in every row/email and must not pick a table.
    host_words: set[str] = set()
    for url in extract_urls_from_text(text):
        host = re.sub(r"^[a-z]+://", "", url.strip().lower()).split("/")[0]
        host_words.update(re.findall(r"[a-z]{2,}", host))
    return {
        w
        for w in words
        if w not in REPORT_TASK_STOPWORDS and w not in host_words
    }


CROSS_PAGE_TASK_RE = re.compile(
    r"\b(research|compare|comparison|versus|vs\.?|find|top\s+\d+|best|cheapest|list\s+of"
    r"|multiple|several|all\s+(?:websites|sites|pages)|each\s+(?:website|site|page|college|company)"
    r"|search|collect)\b",
    re.IGNORECASE,
)


def _wants_multiple_sources(task_description: str) -> bool:
    """Return True when the task asks to combine data from more than one page/site."""
    text = task_description or ""
    if len(extract_urls_from_text(text)) > 1:
        return True
    return bool(CROSS_PAGE_TASK_RE.search(text))


def _select_primary_source_records(
    task_description: str,
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Keep rows from one page/table only, unless the task really asks to merge pages.

    A table extraction task (for example 'extract the attendance table') must not
    mix rows from another page that happened to be visited before. Choose the page
    with the most data rows; ties go to the page that matches the task keywords.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    last_index: dict[str, int] = {}
    for index, rec in enumerate(records):
        if not isinstance(rec, dict):
            continue
        source = str(rec.get("source_url") or rec.get("Source URL") or "").strip()
        key = normalize_url(source) or (source.lower() if source else "")
        groups.setdefault(key, []).append(rec)
        last_index[key] = index
    if len(groups) <= 1:
        return records
    if _wants_multiple_sources(task_description):
        return records

    # Prefer the page whose URL/headers match the task keywords. If several pages
    # match equally, the page with the most data rows wins, and then the page
    # captured last (the agent navigated there to fulfill the task).
    keywords = _task_keywords(task_description)

    def _page_match_score(key: str, recs: list[dict[str, Any]]) -> int:
        header_text = " ".join(
            str(k).lower()
            for rec in recs[:5]
            for k in rec.keys()
            if str(k).lower() not in ("source_url", "contact_email")
        )
        url_text = key.lower()
        header_hits = sum(1 for w in keywords if w in header_text)
        url_hits = sum(1 for w in keywords if w in url_text)
        return header_hits * 3 + url_hits

    best_key = max(
        groups.keys(),
        key=lambda k: (
            _page_match_score(k, groups[k]),
            len(groups[k]),
            last_index[k],
        ),
    )
    best = groups[best_key]
    logger.info(
        "Report uses rows from one source page only (%d of %d record(s)) to avoid mixed tables.",
        len(best),
        len(records),
    )
    return best


def _select_best_schema_records(
    task_description: str,
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """When records use different column sets, keep the set that best fits the task."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for rec in records:
        if not isinstance(rec, dict):
            continue
        keys = tuple(sorted(k for k in rec.keys() if k.lower() != "source_url"))
        if not keys:
            continue
        groups.setdefault(keys, []).append(rec)
    if len(groups) <= 1:
        return records
    keywords = _task_keywords(task_description)
    best_records: list[dict[str, Any]] | None = None
    best_score: tuple[int, int] = (-1, -1)
    def _matches(word: str, text: str) -> bool:
        lowered = text.lower()
        if word in lowered:
            return True
        if len(word) < 4:
            return False
        prefix = word[:5]
        for token in re.findall(r"[a-z]{4,}", lowered):
            if token.startswith(prefix) or prefix.startswith(token[:5]):
                return True
        return False

    for keys, recs in groups.items():
        header_hits = sum(
            1 for k in keys if any(_matches(w, str(k)) for w in keywords)
        )
        value_hits = 0
        for rec in recs[:25]:
            text = " ".join(
                str(v) for k, v in rec.items() if k.lower() != "source_url"
            )
            value_hits += sum(1 for w in keywords if _matches(w, text))
        score = (header_hits * 3 + value_hits, len(recs))
        if score >= best_score:
            best_score = score
            best_records = recs
    if best_records is None or best_score[0] <= 0:
        return records
    return best_records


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
    cleaned = _select_primary_source_records(task_description, cleaned)
    cleaned = _select_best_schema_records(task_description, cleaned)
    cleaned = limit_records_to_requested_count(task_description, cleaned)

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

    title = clean_report_title(task_description)
    try:
        excel_input = ExcelReportInput(
            title=title,
            sheet_name=_clean_sheet_name(title),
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
    report_schema: dict[str, Any] = {
        "type": "object",
        "properties": {
            "has_sufficient_data": {"type": "boolean"},
            "insufficient_reason": {"type": "string"},
            "report_title": {"type": "string"},
            "sheet_name": {"type": "string"},
            "headers": {"type": "array", "items": {"type": "string"}},
            "rows": {
                "type": "array",
                "items": {"type": "array", "items": {"type": "string"}},
            },
        },
        "required": ["has_sufficient_data", "headers", "rows"],
    }
    payload = {
        "model": model_name,
        "stream": False,
        "format": report_schema,
        "options": {"temperature": 0.1, "num_predict": 1536},
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    with httpx.Client(timeout=180.0) as client:
        resp = client.post(f"{base_url}/api/chat", json=payload)
        resp.raise_for_status()
        data = resp.json()
    raw_text = str((data.get("message") or {}).get("content") or "")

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

    llm_title = str(parsed.report_title or "").strip()
    if (
        not llm_title
        or len(llm_title) > 90
        or "http" in llm_title.lower()
        or "[redacted]" in llm_title.lower()
    ):
        llm_title = clean_report_title(task_description)
    llm_sheet = str(parsed.sheet_name or "").strip()
    if not llm_sheet or len(llm_sheet) > 31:
        llm_sheet = _clean_sheet_name(llm_title)
    try:
        excel_input = ExcelReportInput(
            title=llm_title,
            sheet_name=llm_sheet,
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
