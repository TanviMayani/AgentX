"""Shared paths for the saved browser login session used by Playwright MCP.

When AGENTX_CREDENTIAL_KEY is set, saved login state can be stored encrypted
(auth.enc). A legacy plaintext auth.json still works and is encrypted on demand.
"""

import logging
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("google-login-api.browser-profile")

DEFAULT_PROFILE_DIR = Path(__file__).resolve().parent / ".browser-profile"
AUTH_STATE_FILENAME = "auth.json"
AUTH_ENC_FILENAME = "auth.enc"


def get_browser_profile_dir() -> Path:
    """Return the folder that holds saved browser login state."""
    raw = os.getenv("AGENTX_BROWSER_PROFILE_DIR", "").strip()
    path = Path(raw).expanduser() if raw else DEFAULT_PROFILE_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def get_storage_state_path() -> Path:
    """Return the saved Playwright storage state file path."""
    return get_browser_profile_dir() / AUTH_STATE_FILENAME


def get_encrypted_storage_state_path() -> Path:
    """Return the encrypted storage state file path."""
    return get_browser_profile_dir() / AUTH_ENC_FILENAME


def _get_fernet() -> Fernet | None:
    raw_key = (
        os.getenv("AGENTX_CREDENTIAL_KEY", "").strip()
        or os.getenv("GMAIL_ENCRYPTION_KEY", "").strip()
    )
    if not raw_key:
        return None
    try:
        return Fernet(raw_key.encode("utf-8"))
    except Exception:
        return None


def has_saved_login() -> bool:
    """Return True when a saved login state file exists (plain or encrypted)."""
    return (
        get_storage_state_path().is_file()
        or get_encrypted_storage_state_path().is_file()
    )


def encrypt_storage_state_file() -> bool:
    """Encrypt auth.json into auth.enc and remove the plaintext file."""
    plain = get_storage_state_path()
    if not plain.is_file():
        return False
    f = _get_fernet()
    if f is None:
        return False
    try:
        data = plain.read_bytes()
        get_encrypted_storage_state_path().write_bytes(f.encrypt(data))
        plain.unlink()
        logger.info("Saved browser login state was encrypted to auth.enc.")
        return True
    except Exception as exc:
        logger.warning("Could not encrypt saved login state (%s).", type(exc).__name__)
        return False


def materialize_storage_state() -> tuple[str | None, bool]:
    """Return a path Playwright can read and a flag that says it is temporary.

    An existing plaintext auth.json is used as-is. An encrypted auth.enc is
    decrypted to a temporary file that the caller must delete after use.
    """
    plain = get_storage_state_path()
    if plain.is_file():
        return str(plain), False
    enc = get_encrypted_storage_state_path()
    if not enc.is_file():
        return None, False
    f = _get_fernet()
    if f is None:
        logger.warning("Saved login state is encrypted but AGENTX_CREDENTIAL_KEY is missing.")
        return None, False
    try:
        data = f.decrypt(enc.read_bytes())
    except (InvalidToken, ValueError):
        logger.warning("Could not decrypt saved login state.")
        return None, False
    fd, temp_path = tempfile.mkstemp(prefix="agentx_auth_", suffix=".json")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
    except Exception:
        os.unlink(temp_path)
        raise
    return temp_path, True


def cleanup_materialized_storage_state(path: str | None, is_temp: bool) -> None:
    """Delete the temporary decrypted storage state file, if one was made."""
    if not path or not is_temp:
        return
    try:
        if os.path.isfile(path):
            os.unlink(path)
    except OSError:
        pass
