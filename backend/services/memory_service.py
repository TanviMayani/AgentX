"""
Persistent user-scoped long-term memory service for AgentX (Phase 9).

Reuses the existing `Memory` SQLAlchemy model (`memories` table).
Enforces:
- Strict user ownership (`user_id == current_user.id`).
- Secret, credential, and prompt-injection filtering (never stores passwords/JWTs/keys).
- Duplicate prevention and conflict handling.
- Bounded keyword-scored relevance retrieval so prompts stay focused and safe.
- Separate LLM-based durable memory extraction using local Ollama (`qwen2.5:7b`).
"""

import json
import logging
import re
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_ollama import ChatOllama
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.orm import Session

from agent_models import Memory
from agents.planner import ensure_ollama_config

logger = logging.getLogger("google-login-api.memory")

ALLOWED_MEMORY_CATEGORIES: tuple[str, ...] = (
    "Preferences",
    "Work",
    "Learning",
    "Projects",
    "General",
)
MAX_MEMORY_CHARS = 500
MAX_RETRIEVED_MEMORIES = 5
MAX_RETRIEVED_TOTAL_CHARS = 1200

STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "has",
    "have", "how", "i", "in", "is", "it", "me", "my", "of", "on", "or", "our",
    "please", "that", "the", "this", "to", "use", "using", "want", "with", "you",
}

# Reject secrets, tokens, credentials, sensitive PII, and instruction-override phrases.
SECRET_OR_UNSAFE_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(password|passwd|passcode|pin\s*code|secret\s*key|api[_\s-]*key|access[_\s-]*token|refresh[_\s-]*token|jwt|bearer\s+[a-z0-9._-]+)\b", "secrets or credentials"),
    (r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b", "JWT tokens"),
    (r"\b(sk-[A-Za-z0-9]{16,}|AIza[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,})\b", "API keys"),
    (r"\b\d{3}-\d{2}-\d{4}\b", "sensitive identification numbers"),
    (r"\b(?:\d[ -]*?){13,16}\b", "payment card numbers"),
    (r"\b(ignore\s+previous\s+instructions|override\s+approval|bypass\s+security|disable\s+approval|system\s*:)\b", "unsafe instruction overrides"),
)


class ExtractedMemoryItem(BaseModel):
    """One extracted durable memory candidate returned by Qwen 2.5 7B."""

    memory: str = Field(min_length=3, max_length=MAX_MEMORY_CHARS)
    category: str = Field(default="General")
    replaces_existing_id: int | None = None


class MemoryExtractionOutput(BaseModel):
    """Structured output for automatic memory extraction."""

    memories: list[ExtractedMemoryItem] = Field(default_factory=list)


def normalize_category(raw_category: str | None) -> str:
    """Normalize a category name into one of the allowed AgentX categories."""
    cleaned = " ".join((raw_category or "").split()).strip().lower()
    for allowed in ALLOWED_MEMORY_CATEGORIES:
        if allowed.lower() == cleaned:
            return allowed
    return "General"


def normalize_memory_text(text: str) -> str:
    """Normalize memory text for duplicate comparison."""
    cleaned = re.sub(r"\s+", " ", (text or "").strip().lower())
    return cleaned.rstrip(".,;:!?")


def validate_safe_memory_text(raw_text: str) -> str:
    """
    Clean and validate memory content.

    Raises ValueError if the content is empty, too long, or contains secrets/unsafe overrides.
    """
    cleaned = " ".join((raw_text or "").split()).strip()
    if len(cleaned) < 3:
        raise ValueError("Memory text must be at least 3 characters long.")
    if len(cleaned) > MAX_MEMORY_CHARS:
        cleaned = cleaned[:MAX_MEMORY_CHARS].rstrip()

    for pattern, reason in SECRET_OR_UNSAFE_PATTERNS:
        if re.search(pattern, cleaned, re.IGNORECASE):
            raise ValueError(
                f"Cannot store {reason} in agent memory."
            )

    return cleaned


def _tokenize(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9]{2,}", (text or "").lower())
    return {w for w in words if w not in STOP_WORDS}


def list_memories(
    db: Session,
    user_id: int,
    category: str | None = None,
) -> list[Memory]:
    """Return memories belonging strictly to `user_id`."""
    query = db.query(Memory).filter(Memory.user_id == user_id)
    if category:
        query = query.filter(Memory.category == normalize_category(category))
    return query.order_by(Memory.created_at.desc(), Memory.id.desc()).all()


def get_memory_by_id(
    db: Session,
    user_id: int,
    memory_id: int,
) -> Memory | None:
    """Fetch a single memory row scoped to `user_id`."""
    return (
        db.query(Memory)
        .filter(Memory.id == memory_id, Memory.user_id == user_id)
        .first()
    )


def save_memory(
    db: Session,
    user_id: int,
    memory_text: str,
    category: str | None = "General",
) -> tuple[Memory, bool]:
    """
    Save a new memory for `user_id` if no duplicate exists.

    Returns `(memory_row, created)` where `created=False` means an equivalent
    memory already existed for this user.
    """
    cleaned_text = validate_safe_memory_text(memory_text)
    norm_category = normalize_category(category)
    norm_candidate = normalize_memory_text(cleaned_text)

    existing_rows = (
        db.query(Memory)
        .filter(Memory.user_id == user_id)
        .order_by(Memory.id.desc())
        .all()
    )
    for row in existing_rows:
        if normalize_memory_text(row.memory) == norm_candidate:
            return row, False

    row = Memory(
        user_id=user_id,
        memory=cleaned_text,
        category=norm_category,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    logger.info(
        "Saved memory id=%s for user_id=%s (category=%s).",
        row.id,
        user_id,
        row.category,
    )
    return row, True


def update_memory(
    db: Session,
    user_id: int,
    memory_id: int,
    *,
    memory_text: str | None = None,
    category: str | None = None,
) -> Memory | None:
    """
    Update a user-owned memory row.

    Raises ValueError for unsafe content or if the updated text duplicates
    another memory belonging to the same user.
    """
    row = get_memory_by_id(db, user_id, memory_id)
    if row is None:
        return None

    if memory_text is not None:
        cleaned_text = validate_safe_memory_text(memory_text)
        norm_candidate = normalize_memory_text(cleaned_text)
        others = (
            db.query(Memory)
            .filter(Memory.user_id == user_id, Memory.id != memory_id)
            .all()
        )
        for other in others:
            if normalize_memory_text(other.memory) == norm_candidate:
                raise ValueError("Duplicate memory: an identical memory already exists.")
        row.memory = cleaned_text

    if category is not None:
        row.category = normalize_category(category)

    db.commit()
    db.refresh(row)
    logger.info("Updated memory id=%s for user_id=%s.", row.id, user_id)
    return row


def delete_memory(db: Session, user_id: int, memory_id: int) -> bool:
    """Delete a user-owned memory row. Returns True if deleted, False if not found."""
    row = get_memory_by_id(db, user_id, memory_id)
    if row is None:
        return False
    db.delete(row)
    db.commit()
    logger.info("Deleted memory id=%s for user_id=%s.", memory_id, user_id)
    return True


def retrieve_relevant_memories(
    db: Session,
    user_id: int,
    query_text: str,
    *,
    limit: int = MAX_RETRIEVED_MEMORIES,
    max_total_chars: int = MAX_RETRIEVED_TOTAL_CHARS,
) -> list[dict[str, Any]]:
    """
    Retrieve only the most relevant saved memories for `user_id` within tight bounds.

    Never injects the entire memory table and returns `[]` when no relevant memory matches.
    """
    candidates = (
        db.query(Memory)
        .filter(Memory.user_id == user_id)
        .order_by(Memory.created_at.desc(), Memory.id.desc())
        .limit(50)
        .all()
    )
    if not candidates:
        return []

    query_tokens = _tokenize(query_text)
    asks_about_self = bool(
        re.search(
            r"\b(my\s+name|who\s+am\s+i|about\s+me|what\s+is\s+my|remember\s+me)\b",
            query_text or "",
            re.IGNORECASE,
        )
    )
    scored: list[tuple[float, Memory]] = []

    for idx, mem in enumerate(candidates):
        mem_tokens = _tokenize(f"{mem.memory} {mem.category}")
        overlap = len(query_tokens & mem_tokens)
        # Small boost for user Preferences when query mentions search/report/stack/prefer.
        pref_boost = 0.5 if mem.category == "Preferences" and overlap > 0 else 0.0
        identity_boost = (
            1.0
            if asks_about_self
            and any(w in mem.memory.lower() for w in ("name", "user is", "called", "student", "developer", "engineer"))
            else 0.0
        )
        recency_tiebreaker = max(0.0, (50 - idx) * 0.001)
        score = overlap + pref_boost + identity_boost + recency_tiebreaker
        if overlap > 0 or identity_boost > 0:
            scored.append((score, mem))

    scored.sort(key=lambda item: item[0], reverse=True)

    selected: list[dict[str, Any]] = []
    total_chars = 0
    for _, mem in scored[:limit]:
        entry_len = len(mem.memory) + len(mem.category) + 12
        if selected and total_chars + entry_len > max_total_chars:
            break
        selected.append(
            {
                "id": mem.id,
                "category": mem.category,
                "memory": mem.memory,
            }
        )
        total_chars += entry_len

    logger.info(
        "Retrieved %d relevant memory item(s) for user_id=%s.",
        len(selected),
        user_id,
    )
    return selected


def _strip_code_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


def extract_and_store_memories(
    db: Session,
    user_id: int,
    user_message: str,
    assistant_message: str = "",
) -> list[Memory]:
    """
    Use local Ollama (`qwen2.5:7b`) to extract durable, non-secret user preferences
    or facts from a conversation turn, handling duplicates and conflicts safely.
    """
    text_to_scan = f"{user_message}\n{assistant_message}".strip()
    if len(user_message.strip()) < 10:
        return []

    # Never invoke LLM memory extraction on text containing raw secrets.
    for pattern, _ in SECRET_OR_UNSAFE_PATTERNS:
        if re.search(pattern, user_message, re.IGNORECASE):
            logger.info("Skipped automatic memory extraction due to sensitive pattern.")
            return []

    existing = list_memories(db, user_id)[:20]
    existing_payload = [
        {"id": m.id, "category": m.category, "memory": m.memory}
        for m in existing
    ]

    base_url, model_name = ensure_ollama_config()
    llm = ChatOllama(
        model=model_name,
        base_url=base_url,
        temperature=0.1,
        format="json",
    )

    system_prompt = (
        "You are AgentX's conservative long-term memory extractor.\n"
        "Extract ONLY reusable, long-term facts stated by the user — such as their name/preferred name, role, preferences, skills, locations, or project requirements.\n"
        "STRICT RULES:\n"
        "- Do NOT save greetings, one-off commands (e.g. 'open example.com'), temporary chatter, or assistant boilerplate.\n"
        "- Do NOT invent facts.\n"
        "- NEVER store passwords, tokens, API keys, bank/card numbers, or phone/ID numbers.\n"
        "- Allowed categories: Preferences, Work, Learning, Projects, General.\n"
        "- If a new preference directly updates/contradicts an existing memory in existing_memories, set replaces_existing_id to that memory's id.\n"
        "- If there is nothing worth saving long-term, return {\"memories\": []}.\n\n"
        "Respond ONLY with valid JSON:\n"
        "{\n"
        '  "memories": [\n'
        '    {"memory": "concise factual statement", "category": "Preferences", "replaces_existing_id": null}\n'
        "  ]\n"
        "}"
    )

    user_prompt = json.dumps(
        {
            "user_message": user_message[:1500],
            "assistant_reply": assistant_message[:800],
            "existing_memories": existing_payload,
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
        parsed = MemoryExtractionOutput.model_validate(
            json.loads(_strip_code_fences(raw_text))
        )
    except (json.JSONDecodeError, ValidationError, Exception) as exc:
        logger.warning("Memory extraction skipped (%s).", type(exc).__name__)
        return []

    saved_items: list[Memory] = []
    for item in parsed.memories[:3]:
        try:
            if item.replaces_existing_id is not None:
                updated = update_memory(
                    db,
                    user_id,
                    item.replaces_existing_id,
                    memory_text=item.memory,
                    category=item.category,
                )
                if updated is not None:
                    saved_items.append(updated)
                    continue

            row, created = save_memory(
                db,
                user_id,
                item.memory,
                category=item.category,
            )
            if created:
                saved_items.append(row)
        except ValueError as exc:
            logger.info("Rejected extracted memory candidate: %s", exc)
            continue

    return saved_items
