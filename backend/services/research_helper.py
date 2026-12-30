"""
Multi-website research helpers for AgentX (Phase 8).

Handles URL normalization, duplicate URL checks, snapshot link extraction,
dynamic per-page record extraction with source URLs, and record deduplication.
"""

import json
import logging
import re
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from pydantic import BaseModel, Field, ValidationError

from agents.planner import ensure_ollama_config

logger = logging.getLogger("google-login-api.research")

DEFAULT_MAX_PAGES = 30
MAX_ALLOWED_PAGES = 30

RAW_URL_RE = re.compile(r"https?://[^\s<>'\"`)\]]+", re.IGNORECASE)
SNAPSHOT_URL_RE = re.compile(r"-\s*/url:\s*(\S+)", re.IGNORECASE)
SNAPSHOT_LINK_LABEL_RE = re.compile(r'link\s+"([^"]+)"', re.IGNORECASE)
MULTI_PAGE_TASK_RE = re.compile(
    r"\b(research|multi|websites?|pages?|links?|follow|pagination|next\s+page|compare|collect|find\s+\w+"
    r"|top\s+\d+|best|cheapest|nearby|popular|list\s+of)\b",
    re.IGNORECASE,
)


REQUESTED_COUNT_RE = re.compile(
    r"\b(?:top|best|first)\s+(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)(?!\d)"
    r"|\b(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten)\s+(?:top|best|first)\b",
    re.IGNORECASE,
)
NUMBER_WORDS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
}


def requested_item_count(task_description: str) -> int | None:
    """Return N when the task asks for 'top N', 'best N', 'N best', or 'first N'."""
    match = REQUESTED_COUNT_RE.search(task_description or "")
    if not match:
        return None
    raw = (match.group(1) or match.group(2) or "").lower()
    count = int(raw) if raw.isdigit() else NUMBER_WORDS.get(raw)
    if not count or count < 1:
        return None
    return min(count, 100)


class PageExtractionSchema(BaseModel):
    """Structured per-page extraction output from Qwen 2.5 7B."""

    fields: list[str] = Field(default_factory=list)
    records: list[dict[str, Any]] = Field(default_factory=list)
    relevant_next_urls: list[str] = Field(default_factory=list)
    enough_information: bool = False


def normalize_url(raw_url: str) -> str:
    """Normalize an http/https URL so duplicate checks catch trailing slash/fragment differences."""
    cleaned = (raw_url or "").strip().rstrip(".,;:")
    parsed = urlparse(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    scheme = parsed.scheme.lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    return urlunparse((scheme, netloc, path, "", parsed.query, ""))


def extract_urls_from_text(text: str) -> list[str]:
    """Extract unique normalized http/https URLs mentioned in a prompt or text."""
    urls: list[str] = []
    seen: set[str] = set()
    for match in RAW_URL_RE.findall(text or ""):
        norm = normalize_url(match)
        if norm and norm not in seen:
            seen.add(norm)
            urls.append(norm)
    return urls


def is_duplicate_url(url: str, visited_urls: list[str]) -> bool:
    """Return True if a normalized URL has already been visited."""
    norm = normalize_url(url)
    if not norm:
        return True
    visited_set = {normalize_url(u) for u in visited_urls if normalize_url(u)}
    return norm in visited_set


def next_unvisited_candidate(
    candidate_urls: list[str],
    visited_urls: list[str],
) -> str | None:
    """Return the first valid unvisited http/https candidate URL, or None."""
    for candidate in candidate_urls:
        norm = normalize_url(candidate)
        if norm and not is_duplicate_url(norm, visited_urls):
            return norm
    return None


def extract_links_from_snapshot(
    snapshot_text: str,
    base_url: str | None = None,
) -> list[dict[str, str]]:
    """
    Parse hyperlink entries (`- /url: ...`) from a Playwright MCP snapshot.

    Resolves relative links using `base_url` and filters to http/https URLs.
    """
    if not snapshot_text:
        return []

    links: list[dict[str, str]] = []
    seen_urls: set[str] = set()
    last_label = ""

    for line in snapshot_text.splitlines():
        label_match = SNAPSHOT_LINK_LABEL_RE.search(line)
        if label_match:
            last_label = label_match.group(1).strip()

        url_match = SNAPSHOT_URL_RE.search(line)
        if url_match:
            raw_href = url_match.group(1).strip()
            resolved = urljoin(base_url, raw_href) if base_url else raw_href
            norm = normalize_url(resolved)
            if norm and norm not in seen_urls:
                seen_urls.add(norm)
                links.append(
                    {
                        "label": last_label or norm,
                        "url": norm,
                    }
                )
            last_label = ""

    return links


def is_multi_page_research_task(task_description: str) -> bool:
    """Return True when the task implies visiting multiple pages or websites."""
    urls = extract_urls_from_text(task_description)
    if len(urls) > 1:
        return True
    return bool(MULTI_PAGE_TASK_RE.search(task_description or ""))


def _strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def strip_playwright_boilerplate(text: str) -> str:
    """Remove Playwright code/header wrappers so Qwen sees actual webpage content."""
    if not text:
        return ""
    cleaned = re.sub(
        r"###\s*Ran Playwright code\s*```[\s\S]*?```\s*",
        "",
        text,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"###\s*Events[\s\S]*$", "", cleaned, flags=re.IGNORECASE)
    return cleaned.strip()


def is_raw_browser_dump(text: str) -> bool:
    """Return True when text is a raw Playwright page/tool dump."""
    if not text:
        return False
    markers = (
        "### Ran Playwright code",
        "### Snapshot",
        "### Page",
        "### Error",
        "```yaml",
    )
    return any(marker in text for marker in markers)


def summarize_browser_output(text: str, max_items: int = 8) -> str:
    """Build a short readable summary from a raw Playwright page dump."""
    if not text:
        return ""

    url_match = re.search(r"Page URL:\s*(\S+)", text, re.IGNORECASE)
    title_match = re.search(r"Page Title:\s*([^\n]+)", text, re.IGNORECASE)
    status_match = re.search(r"HTTP status:\s*(\d+)", text, re.IGNORECASE)
    url = url_match.group(1).strip() if url_match else ""
    title = title_match.group(1).strip() if title_match else ""

    snapshot_match = re.search(
        r"###\s*Snapshot\s*```(?:yaml)?\s*([\s\S]*?)```", text, re.IGNORECASE
    )
    snapshot_text = snapshot_match.group(1) if snapshot_match else text
    label_pattern = re.compile(
        r'^\s*-\s*(?:heading|link|button|textbox|combobox|checkbox|tab|menuitem|paragraph)'
        r'\s+"([^"]{2,120})"',
        re.IGNORECASE | re.MULTILINE,
    )
    highlights: list[str] = []
    seen: set[str] = set()
    for match in label_pattern.finditer(snapshot_text):
        label = match.group(1).strip()
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        highlights.append(label)
        if len(highlights) >= max_items:
            break

    lines: list[str] = []
    if title or url:
        header = title or "Untitled page"
        if status_match:
            header = f"{header} (HTTP {status_match.group(1)})"
        lines.append(f"Last page checked: {header}")
    if url:
        lines.append(url)
    if highlights:
        lines.append("")
        lines.append("Visible page items:")
        lines.extend(f"- {item}" for item in highlights)
    return "\n".join(lines).strip()


def extract_form_elements_from_snapshot(snapshot_text: str) -> list[dict[str, str]]:
    """
    Extract form input/select/button elements with their Playwright ref IDs from
    a browser snapshot so the agent can target them precisely (e.g. ref="e27")
    instead of guessing descriptive names like "username" or "role".

    Handles multiple snapshot formats:
      - [ref=e27]
      - ref="e27" / ref='e27'
      - ref: e27
    """
    if not snapshot_text:
        return []

    elements: list[dict[str, str]] = []
    seen_refs: set[str] = set()

    ref_patterns = [
        re.compile(r"\[ref=([^\]]+)\]"),
        re.compile(r'ref=["\']([^"\']+)["\']'),
        re.compile(r"ref:\s*(\S+)"),
        re.compile(r"\b(ref|id)=([^\s,]+)"),
        re.compile(r"\[([e][0-9]+)\]"),
    ]

    for line in snapshot_text.splitlines():
        ref_match = None
        for pat in ref_patterns:
            ref_match = pat.search(line)
            if ref_match:
                # For pattern 4 (ref=x or id=x), group 2 is the value; for others, group 1.
                ref = ref_match.group(2) if ref_match.re.pattern.startswith(r"\b(ref|id)=") else ref_match.group(1)
                break

        if not ref_match:
            continue

        ref = ref_match.group(1)
        if ref in seen_refs:
            continue
        seen_refs.add(ref)

        lower = line.lower()
        if any(k in lower for k in ("input", "textbox", "text field", "password", "email", "username")):
            elem_type = "input"
        elif any(k in lower for k in ("select", "dropdown", "combobox")):
            elem_type = "select"
        elif any(k in lower for k in ("button", "submit")):
            elem_type = "button"
        else:
            elem_type = "unknown"

        elements.append(
            {
                "ref": ref,
                "type": elem_type,
                "description": line.strip()[:200],
            }
        )

    return elements


RANKED_TASK_RE = re.compile(
    r"\b(top|highest|best|most\s+paid|highest[- ]paid|high[- ]paying|"
    r"highest[- ]paying|top[- ]paying|best[- ]paying|rank(?:ed|ing)?|leading)\b",
    re.IGNORECASE,
)
SALARY_KEY_HINTS = ("salary", "pay", "compensation", "income", "wage")
MONEY_VALUE_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([km])?\b", re.IGNORECASE)


def _parse_money_value(value: Any) -> float | None:
    """Parse a salary-like value such as '$829,161', '374000', or '$374K'."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value or "").strip()
    if not text:
        return None
    match = MONEY_VALUE_RE.search(text)
    if not match:
        return None
    try:
        amount = float(match.group(1).replace(",", ""))
    except ValueError:
        return None
    unit = (match.group(2) or "").lower()
    if unit == "k":
        amount *= 1_000
    elif unit == "m":
        amount *= 1_000_000
    return amount


def limit_records_to_requested_count(
    task_description: str,
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Cut the record list to the count the task asks for ('top 5', '5 best', etc.)."""
    count = requested_item_count(task_description)
    if not count or len(records) <= count:
        return records
    return records[:count]


def rank_records_by_salary(
    task_description: str,
    records: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Sort records by a salary/pay column from high to low when the task asks for a
    top/highest-paid ranking. Records without a readable salary stay at the end.
    """
    if not records or not RANKED_TASK_RE.search(task_description or ""):
        return records

    salary_key: str | None = None
    for rec in records:
        if not isinstance(rec, dict):
            continue
        for key in rec.keys():
            key_lower = str(key).lower()
            if key_lower == "source_url":
                continue
            if any(hint in key_lower for hint in SALARY_KEY_HINTS):
                salary_key = key
                break
        if salary_key:
            break
    if salary_key is None:
        return records

    indexed = list(enumerate(records))
    parsed = {idx: _parse_money_value(rec.get(salary_key)) for idx, rec in indexed if isinstance(rec, dict)}
    if sum(1 for value in parsed.values() if value is not None) < 2:
        return records

    def sort_key(item: tuple[int, dict[str, Any]]) -> tuple[int, float, int]:
        idx, _ = item
        value = parsed.get(idx)
        if value is None:
            return (1, 0.0, idx)
        return (0, -value, idx)

    return [rec for _, rec in sorted(indexed, key=sort_key)]


_NUMERIC_VALUE_RE = re.compile(r"[\d.,%$₹ ]+")
_RECORD_SKIP_KEYS = {
    "source_url", "contact_email", "sr.", "sr", "sr no", "sr no.", "sr. no.",
    "sr. no", "row_number", "row number",
}


def _value_in_text(compact_text: str, plain_text: str, value: str) -> bool:
    """Return True when a value appears in the text (compact or as a whole token)."""
    compact = "".join(str(value).lower().split())
    if not compact:
        return True
    if len(compact) >= 4 and compact in compact_text:
        return True
    pattern = r"(?<![\w.])" + re.escape(str(value).strip().lower()) + r"(?![\w.])"
    return bool(re.search(pattern, plain_text))


def record_missing_lines(
    answer: str,
    records: list[dict[str, Any]],
    max_rows: int = 40,
) -> list[str]:
    """Return '- Key: value; ...' lines for records whose data is not in the text."""
    plain_text = " ".join(str(answer or "").lower().split())
    compact_text = "".join(plain_text.split())
    lines: list[str] = []
    for record in records or []:
        if not isinstance(record, dict):
            continue
        pairs: list[tuple[str, str]] = []
        for key, value in record.items():
            clean_key = " ".join(str(key).split()).strip()
            if not clean_key or clean_key.lower() in _RECORD_SKIP_KEYS:
                continue
            val = " ".join(str(value).split()) if value is not None else ""
            if not val or val.lower() == clean_key.lower():
                continue
            pairs.append((clean_key, val))
        if not pairs:
            continue
        labels = [v for _, v in pairs if not _NUMERIC_VALUE_RE.fullmatch(v) and len("".join(v.split())) >= 3]
        numbers = [v for _, v in pairs if _NUMERIC_VALUE_RE.fullmatch(v)]
        if labels:
            covered = any(_value_in_text(compact_text, plain_text, v) for v in labels) and (
                not numbers or any(_value_in_text(compact_text, plain_text, v) for v in numbers)
            )
        else:
            covered = all(_value_in_text(compact_text, plain_text, v) for _, v in pairs)
        if covered:
            continue
        lines.append("- " + "; ".join(f"{k}: {v}" for k, v in pairs))
        if len(lines) >= max_rows:
            break
    return lines


def deduplicate_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Remove duplicate extracted records across pages while preserving insertion order.

    Comparison ignores `source_url` casing/trailing slashes and normalizes strings so
    identical records observed twice are collapsed into one.
    """
    unique: list[dict[str, Any]] = []
    seen_signatures: set[str] = set()

    for rec in records:
        if not isinstance(rec, dict):
            continue
        cleaned_rec: dict[str, Any] = {}
        sig_parts: list[tuple[str, str]] = []
        has_content = False

        for key, value in rec.items():
            clean_key = " ".join(str(key).split()).strip()
            if not clean_key:
                continue
            val_str = "" if value is None else " ".join(str(value).split()).strip()
            if clean_key.lower() == "source_url" and val_str:
                val_str = normalize_url(val_str) or val_str
            cleaned_rec[clean_key] = val_str
            if val_str and clean_key.lower() != "source_url":
                has_content = True
            sig_parts.append((clean_key.lower(), val_str.lower()))

        if not has_content:
            continue

        sig = json.dumps(sorted(sig_parts), ensure_ascii=False)
        if sig not in seen_signatures:
            seen_signatures.add(sig)
            unique.append(cleaned_rec)

    return unique


def extract_page_records(
    *,
    task_description: str,
    page_url: str,
    snapshot_text: str,
    discovered_links: list[dict[str, str]] | None = None,
    existing_records: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Use Qwen 2.5 7B to dynamically extract task-relevant structured records from a page snapshot.

    Always attaches `source_url` to each extracted record and never invents missing values.
    """
    if not snapshot_text or not snapshot_text.strip():
        return {
            "records": [],
            "relevant_next_urls": [],
            "enough_information": False,
        }

    base_url, model_name = ensure_ollama_config()
    llm = ChatOllama(
        model=model_name,
        base_url=base_url,
        temperature=0.1,
        format="json",
        num_predict=2048,
    )

    norm_page_url = normalize_url(page_url) or page_url
    available_links = (discovered_links or [])[:15]
    cleaned_snapshot = strip_playwright_boilerplate(snapshot_text) or snapshot_text

    preferred_fields: list[str] = []
    for existing in existing_records or []:
        if isinstance(existing, dict):
            for key in existing.keys():
                if key not in preferred_fields:
                    preferred_fields.append(key)

    system_prompt = (
        "You are AgentX's dynamic information extractor.\n"
        "Given the user's research task and ONE webpage's snapshot, extract relevant structured records.\n"
        "Rules (STRICT):\n"
        "- If `preferred_schema_fields` is non-empty, reuse those exact column names so records align across pages.\n"
        "- Otherwise choose concise, clear field names that fit the task.\n"
        "- Extract ONLY real facts explicitly visible in the snapshot; ignore cookie notices, navigation menus, and ads.\n"
        "- If the snapshot starts with a '### Visible Page Tables (exact page data)' section, use its rows as the primary data source and keep the table column names as field names.\n"
        "- If the page has a ranked table or numbered list (for example Rank | Specialty | Average), extract those rows in the exact order shown and copy the exact names and values. Do not skip higher ranks.\n"
        "- If the task asks for a specific number of items (for example 'top 3'), extract at most that many top-ranked rows in the page's own order.\n"
        "- Copy numbers exactly as shown, including currency symbols and commas.\n"
        "- If a field is missing from the page, use empty string \"\" — NEVER invent or guess values.\n"
        "- Every record MUST include \"source_url\" set to the provided page_url.\n"
        "- If the task asks to follow links, paginate, or collect across pages and relevant unvisited links exist in discovered_links, include up to 3 relevant URLs in relevant_next_urls.\n"
        "- Set enough_information=true if the task goal is already satisfied with what has been collected.\n\n"
        "Respond ONLY with valid JSON matching:\n"
        "{\n"
        '  "fields": ["Field 1", "Field 2", "source_url"],\n'
        '  "records": [{"Field 1": "...", "Field 2": "...", "source_url": "https://..."}],\n'
        '  "relevant_next_urls": ["https://..."],\n'
        '  "enough_information": true or false\n'
        "}"
    )

    user_prompt = json.dumps(
        {
            "task": task_description,
            "page_url": norm_page_url,
            "preferred_schema_fields": preferred_fields,
            "snapshot": cleaned_snapshot[:16000],
            "discovered_links": available_links,
            "records_collected_so_far": len(existing_records or []),
        },
        ensure_ascii=False,
    )

    try:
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
        parsed = PageExtractionSchema.model_validate(
            json.loads(_strip_code_fences(raw_text))
        )
    except (json.JSONDecodeError, ValidationError, Exception) as exc:
        logger.warning(
            "Dynamic page extraction fallback for '%s' (%s).",
            norm_page_url,
            type(exc).__name__,
        )
        return {
            "records": [],
            "relevant_next_urls": [],
            "enough_information": False,
        }

    records_with_source: list[dict[str, Any]] = []
    for rec in parsed.records:
        if not isinstance(rec, dict):
            continue
        item = dict(rec)
        item["source_url"] = norm_page_url
        records_with_source.append(item)

    valid_next_urls: list[str] = []
    for candidate in parsed.relevant_next_urls:
        norm = normalize_url(candidate)
        if norm and norm != norm_page_url and norm not in valid_next_urls:
            valid_next_urls.append(norm)

    cleaned_records = deduplicate_records(records_with_source)
    logger.info(
        "Extracted %d record(s) from '%s' (next_links=%d).",
        len(cleaned_records),
        norm_page_url,
        len(valid_next_urls),
    )
    return {
        "records": cleaned_records,
        "relevant_next_urls": valid_next_urls,
        "enough_information": parsed.enough_information,
    }
