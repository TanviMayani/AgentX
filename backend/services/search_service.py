"""
Dynamic Web Search service for AgentX (Phase 11).

Uses free DuckDuckGo search (`ddgs`) so no paid external API key is required.
Validates and deduplicates all returned URLs, prevents Qwen 2.5 7B from
hallucinating unverified URLs, and extracts publicly visible contact emails
strictly from observed page text.
"""

import json
import logging
import re
from typing import Any

from ddgs import DDGS
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from pydantic import BaseModel, Field, ValidationError

from agents.planner import ensure_ollama_config
from mcp_service import validate_safe_url
from services.research_helper import normalize_url

logger = logging.getLogger("google-login-api.search")

MAX_SEARCH_RESULTS = 20
EMAIL_EXTRACT_RE = re.compile(
    r"\b([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})\b"
)
NON_CONTACT_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".css", ".js")


class SearchSelectionSchema(BaseModel):
    """Structured selection of verified search result URLs returned by Qwen."""

    selected_urls: list[str] = Field(default_factory=list)
    rationale: str = Field(default="")


def _strip_code_fences(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def clean_search_query(task_description: str) -> str:
    """Distill a verbose task instruction into a focused web search query."""
    cleaned = " ".join((task_description or "").split()).strip()
    cleaned = EMAIL_EXTRACT_RE.sub("", cleaned)
    cleaned = re.sub(
        r"\b(and\s+)?(create|prepare|generate|build|export|make)\s+(an?\s+)?(detailed\s+)?(excel|xlsx|spreadsheet|report)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(and\s+)?(send|mail|email|forward|share|deliver|draft|prepare)\s+(it|this|that|the\s+report|personalized\s+emails?|application\s+emails?|emails?)?\s*(to|with)?\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\b(collect\s+details|compare\s+them|compare\s+requirements)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"^\s*(search\s+for|search|find\s+out|find|look\s+up)\s+", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"[,;]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .;-")
    return (cleaned or task_description)[:180]


LOW_PRIORITY_BOT_DOMAINS: tuple[str, ...] = (
    "indeed.com",
    "in.indeed.com",
    "linkedin.com",
    "glassdoor.com",
    "glassdoor.co.in",
    "naukri.com",
    "ambitionbox.com",
    "monster.com",
    "ziprecruiter.com",
)


def _is_likely_bot_walled_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(domain in lowered for domain in LOW_PRIORITY_BOT_DOMAINS)


SEARCH_BACKENDS: tuple[str, ...] = (
    "google",
    "duckduckgo",
    "yahoo",
    "html",
    "lite",
    "yandex",
    "auto",
)


def _filter_verified_hits(raw_hits: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Validate and deduplicate raw search results into clean http/https entries."""
    verified_results: list[dict[str, str]] = []
    seen_urls: set[str] = set()

    for hit in raw_hits:
        if not isinstance(hit, dict):
            continue
        raw_url = str(hit.get("href") or hit.get("url") or "").strip()
        if not raw_url:
            continue
        try:
            safe_url = validate_safe_url(raw_url)
        except ValueError:
            continue

        norm_url = normalize_url(safe_url)
        if not norm_url or norm_url in seen_urls:
            continue
        seen_urls.add(norm_url)

        title = " ".join(str(hit.get("title") or norm_url).split()).strip()[:200]
        description = " ".join(
            str(hit.get("body") or hit.get("snippet") or hit.get("description") or "").split()
        ).strip()[:400]

        verified_results.append(
            {
                "title": title,
                "url": norm_url,
                "description": description,
            }
        )
    # Prefer open-access public pages over strict anti-bot aggregators while keeping fallbacks.
    verified_results.sort(key=lambda item: _is_likely_bot_walled_url(item["url"]))
    return verified_results


def search_web_results(
    query: str,
    *,
    max_results: int = MAX_SEARCH_RESULTS,
    ddgs_client_factory=None,
) -> dict[str, Any]:
    """
    Search the internet using `ddgs` multi-engine search and return verified,
    deduplicated results. Every URL is checked with `validate_safe_url`.
    Never invents or fabricates search results on failure.
    """
    cleaned_query = clean_search_query(query)
    if not cleaned_query:
        return {
            "success": False,
            "query": "",
            "results": [],
            "error": "Search query cannot be empty.",
        }

    bounded_limit = min(max(1, max_results), 20)
    logger.info("Running dynamic web search for query (len=%d).", len(cleaned_query))

    verified_results: list[dict[str, str]] = []
    try:
        if ddgs_client_factory:
            client = ddgs_client_factory()
            raw_hits = list(client.text(cleaned_query, max_results=bounded_limit))
            verified_results = _filter_verified_hits(raw_hits)
        else:
            last_exc: Exception | None = None
            for backend_name in SEARCH_BACKENDS:
                try:
                    raw_hits = list(
                        DDGS().text(
                            cleaned_query,
                            max_results=bounded_limit,
                            backend=backend_name,
                        )
                    )
                    candidate_verified = _filter_verified_hits(raw_hits)
                    if candidate_verified:
                        verified_results = candidate_verified
                        break
                except Exception as exc:
                    last_exc = exc
                    continue
            if not verified_results and last_exc is not None:
                raise last_exc
    except Exception as exc:
        logger.warning("Web search failed (%s: %s).", type(exc).__name__, exc)
        return {
            "success": False,
            "query": cleaned_query,
            "results": [],
            "error": f"Web search unavailable or failed: {type(exc).__name__}",
        }

    logger.info(
        "Web search returned %d verified unique result(s).",
        len(verified_results),
    )
    return {
        "success": len(verified_results) > 0,
        "query": cleaned_query,
        "results": verified_results,
        "error": None if verified_results else "No valid public URLs returned by search.",
    }


def select_relevant_search_results(
    *,
    task_description: str,
    search_results: list[dict[str, str]],
    max_urls: int = 3,
) -> list[str]:
    """
    Ask Qwen 2.5 7B to pick the most relevant URLs strictly from verified search results.

    Guarantees zero LLM-hallucinated URLs by intersecting against `search_results`.
    """
    if not search_results:
        return []

    verified_by_norm = {
        normalize_url(item["url"]): item["url"]
        for item in search_results
        if item.get("url") and normalize_url(item["url"])
    }
    if not verified_by_norm:
        return []

    fallback_urls = [item["url"] for item in search_results[:max_urls]]

    try:
        base_url, model_name = ensure_ollama_config()
        llm = ChatOllama(
            model=model_name,
            base_url=base_url,
            temperature=0.1,
            format="json",
            num_predict=400,
        )
        system_prompt = (
            "You are AgentX's Search Result Selector.\n"
            "Select up to the requested number of most relevant URLs strictly from `verified_results`.\n"
            "Prefer open-access articles, official company pages, career pages, and public guides over login/bot-blocked sites (like Indeed, LinkedIn, Glassdoor, Naukri) when good open sources exist.\n"
            "Respond ONLY with valid JSON matching:\n"
            '{"selected_urls": ["https://..."], "rationale": "short reason"}\n'
            "STRICT RULE: Only return exact URLs copied from `verified_results`. Never invent URLs."
        )
        user_prompt = json.dumps(
            {
                "task": task_description,
                "max_urls": max_urls,
                "verified_results": search_results,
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
        parsed = SearchSelectionSchema.model_validate(
            json.loads(_strip_code_fences(raw_text))
        )
        chosen: list[str] = []
        for candidate in parsed.selected_urls:
            norm = normalize_url(candidate)
            if norm in verified_by_norm and verified_by_norm[norm] not in chosen:
                chosen.append(verified_by_norm[norm])
            if len(chosen) >= max_urls:
                break
        return chosen or fallback_urls
    except (json.JSONDecodeError, ValidationError, Exception) as exc:
        logger.warning(
            "Search selection fallback used (%s); returning top verified hits.",
            type(exc).__name__,
        )
        return fallback_urls


def extract_verified_emails_from_text(text: str) -> list[str]:
    """Extract unique email addresses genuinely observed in crawled web content."""
    if not text:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for match in EMAIL_EXTRACT_RE.findall(text):
        lowered = match.strip().lower()
        if any(lowered.endswith(ext) for ext in NON_CONTACT_EXTENSIONS):
            continue
        if lowered not in seen:
            seen.add(lowered)
            found.append(match.strip())
    return found
