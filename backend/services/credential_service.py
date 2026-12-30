"""Secure storage helpers for task login credentials.

Passwords and usernames given in a task are removed from the saved task text,
encrypted with Fernet, and stored in the `task_credentials` table. They are
decrypted only inside the backend at login execution time.
"""

import json
import os
import re
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

LOGIN_USERNAME_RE = re.compile(
    r"\b(?:user\s*name|username|user\s*id|login\s*id)\s*(?:is|:|=|-)?\s*[\"']?([^\s,;\"']+)",
    re.IGNORECASE,
)
LOGIN_WITH_USERNAME_RE = re.compile(
    r"\b(?:log\s*in|login|sign\s*in|signin|authenticate)\s+(?:with|using)\s+"
    r"(?:user\s*name|username|user\s*id|login\s*id|email|enrollment(?:\s*no\.?)?)?\s*[:=]?\s*[\"']?([^\s,;\"']+)",
    re.IGNORECASE,
)
LOGIN_PASSWORD_RE = re.compile(
    r"\b(?:password|passwd|pwd)\s*(?:is|:|=|-)?\s*[\"']?([^\s,;\"']+)",
    re.IGNORECASE,
)
LOGIN_ROLE_RE = re.compile(
    r"\brole\s*(?:is|:|=|-)?\s*(?:as\s+)?([A-Za-z]+)\b|\bas\s+(?:an?\s+)?(student|staff|faculty|teacher|admin|employee)\b",
    re.IGNORECASE,
)


def parse_login_credentials(task_text: str) -> dict[str, str]:
    """Read optional username, password, and role given in text."""
    text = task_text or ""
    username_match = LOGIN_USERNAME_RE.search(text)
    if not username_match:
        candidate = LOGIN_WITH_USERNAME_RE.search(text)
        if candidate:
            raw_value = candidate.group(1).strip().strip(":,.;")
            if raw_value.lower() in {
                "username", "user", "password", "passwd", "pwd", "role",
                "student", "staff", "faculty", "and", "the", "a", "an", "to",
            } or raw_value.endswith(":"):
                candidate = None
            else:
                username_match = candidate
    password_match = LOGIN_PASSWORD_RE.search(text)
    role_match = LOGIN_ROLE_RE.search(text)
    role = ""
    if role_match:
        role = (role_match.group(1) or role_match.group(2) or "").strip()
    def _clean(match: re.Match[str] | None) -> str:
        if not match:
            return ""
        value = match.group(1).strip()
        if value.lower() in ("[redacted]", "redacted"):
            return ""
        return value

    return {
        "username": _clean(username_match),
        "password": _clean(password_match),
        "role": role,
    }


def _mask_value(text: str, label_pattern: str, value: str) -> str:
    if not value:
        return text
    pattern = re.compile(
        r"(" + label_pattern + r"\s*(?:is|:|=|-)?\s*[\"']?)"
        + re.escape(value)
        + r"([\"']?)",
        re.IGNORECASE,
    )
    return pattern.sub(r"\1[REDACTED]\2", text)


def extract_and_redact_task_credentials(task_text: str) -> tuple[dict[str, str], str]:
    """Return parsed credentials and task text with credential values masked."""
    text = task_text or ""
    creds = parse_login_credentials(text)
    sanitized = text
    if creds.get("password"):
        sanitized = _mask_value(
            sanitized, r"\b(?:password|passwd|pwd)", creds["password"]
        )
    if creds.get("username"):
        sanitized = _mask_value(
            sanitized,
            r"\b(?:user\s*name|username|user\s*id|login\s*id)",
            creds["username"],
        )
        sanitized = re.sub(
            r"((?:log\s*in|login|sign\s*in|signin)\s+(?:with|using)\s+[\"']?)"
            + re.escape(creds["username"]),
            r"\1[REDACTED]",
            sanitized,
            flags=re.IGNORECASE,
        )
    if not (creds.get("username") or creds.get("password")):
        return {}, sanitized
    return creds, sanitized


def redact_credential_values(text: str | None, creds: dict[str, str] | None) -> str:
    """Replace any credential values in text before saving or logging it."""
    cleaned = text or ""
    if not creds:
        return cleaned
    for key in ("password", "username"):
        value = (creds.get(key) or "").strip()
        if value:
            cleaned = cleaned.replace(value, "[REDACTED]")
    return cleaned


def _get_fernet() -> Fernet:
    raw_key = (
        os.getenv("AGENTX_CREDENTIAL_KEY", "").strip()
        or os.getenv("GMAIL_ENCRYPTION_KEY", "").strip()
    )
    if not raw_key:
        raise RuntimeError(
            "AGENTX_CREDENTIAL_KEY (or GMAIL_ENCRYPTION_KEY) must be set in backend/.env "
            "to save task login credentials."
        )
    try:
        return Fernet(raw_key.encode("utf-8"))
    except Exception as exc:
        raise RuntimeError("Invalid AGENTX_CREDENTIAL_KEY format. Use a Fernet key.") from exc


def encrypt_credentials(creds: dict[str, str]) -> str:
    """Encrypt credential fields into one Fernet token."""
    payload = {
        "username": creds.get("username", ""),
        "password": creds.get("password", ""),
        "role": creds.get("role", ""),
    }
    raw = json.dumps(payload, ensure_ascii=False)
    return _get_fernet().encrypt(raw.encode("utf-8")).decode("utf-8")


def decrypt_credentials(cipher_text: str | None) -> dict[str, str]:
    """Decrypt a stored credential token. Returns an empty dict on failure."""
    if not cipher_text:
        return {}
    try:
        raw = _get_fernet().decrypt(cipher_text.encode("utf-8")).decode("utf-8")
        data: Any = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        return {
            "username": str(data.get("username") or ""),
            "password": str(data.get("password") or ""),
            "role": str(data.get("role") or ""),
        }
    except (InvalidToken, ValueError, RuntimeError):
        return {}
