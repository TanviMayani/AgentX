"""Unit tests for credential parsing, redaction, and encryption."""

from cryptography.fernet import Fernet

from services.credential_service import (
    decrypt_credentials,
    encrypt_credentials,
    extract_and_redact_task_credentials,
    parse_login_credentials,
    redact_credential_values,
)


def test_parse_login_credentials_basic():
    creds = parse_login_credentials(
        "login as student username: s101 password: secret123"
    )
    assert creds["username"] == "s101"
    assert creds["password"] == "secret123"
    assert creds["role"] == "student"


def test_extract_and_redact_removes_values():
    creds, text = extract_and_redact_task_credentials(
        "Login with username s101 and password secret123, then open dashboard."
    )
    assert creds["username"] == "s101"
    assert creds["password"] == "secret123"
    assert "s101" not in text
    assert "secret123" not in text
    assert "[REDACTED]" in text


def test_redact_credential_values():
    out = redact_credential_values(
        "typed s101 and secret123 on page", {"username": "s101", "password": "secret123"}
    )
    assert "s101" not in out
    assert "secret123" not in out
    assert out.count("[REDACTED]") == 2


def test_encrypt_decrypt_roundtrip(monkeypatch):
    monkeypatch.setenv("AGENTX_CREDENTIAL_KEY", Fernet.generate_key().decode())
    creds = {"username": "u1", "password": "p1", "role": "student"}
    token = encrypt_credentials(creds)
    assert token != "p1"
    assert decrypt_credentials(token) == creds
