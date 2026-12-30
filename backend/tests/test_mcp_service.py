"""Unit tests for MCP service URL safety, sanitizing, and content limits."""

import pytest

from mcp_service import (
    _extract_text_content,
    sanitize_arguments_for_storage,
    validate_safe_url,
)


class _FakeItem:
    def __init__(self, text):
        self.text = text


class _FakeResult:
    def __init__(self, text):
        self.content = [_FakeItem(text)]


def test_extract_text_content_keeps_long_snapshot():
    long_text = "x" * 15000
    out = _extract_text_content(_FakeResult(long_text))
    assert len(out) == 15000
    assert "truncated" not in out


def test_validate_safe_url_allows_public_https():
    assert validate_safe_url("https://example.com/page") == "https://example.com/page"


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8000/admin",
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data",
        "http://[::1]/",
        "ftp://example.com/file",
        "javascript:alert(1)",
    ],
)
def test_validate_safe_url_blocks_unsafe(url):
    with pytest.raises(ValueError):
        validate_safe_url(url)


def test_sanitize_arguments_redacts_credentials():
    out = sanitize_arguments_for_storage(
        {"target": "e2", "element": "Password field", "text": "secret123"}
    )
    assert out["text"] == "[REDACTED]"
    assert "secret123" not in str(out)
