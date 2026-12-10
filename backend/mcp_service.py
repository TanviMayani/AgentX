"""
Playwright MCP client service for AgentX.

Connects to the official `@playwright/mcp` server over stdio using the official
Python `mcp` SDK, discovers available browser tools, and runs a controlled
read-only browser verification against `https://example.com`.
"""

import asyncio
from dataclasses import dataclass
import logging
import os
import shutil
import sys
from typing import Any
from urllib.parse import urlparse

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

logger = logging.getLogger("google-login-api.mcp")

PLAYWRIGHT_MCP_PACKAGE = "@playwright/mcp"
CONTROLLED_TEST_URL = "https://example.com"
MCP_CONNECT_TIMEOUT_SECONDS = 30
MCP_TOOL_TIMEOUT_SECONDS = 45
MAX_PAGE_CONTENT_CHARS = 4000
ALLOWED_BROWSER_TOOLS: tuple[str, ...] = (
    "browser_navigate",
    "browser_snapshot",
    "browser_navigate_back",
    "browser_press_key",
    "browser_wait_for",
    "browser_find",
)
ALLOWED_SCROLL_KEYS: frozenset[str] = frozenset(
    {"PageDown", "PageUp", "Home", "End", "ArrowDown", "ArrowUp"}
)
APPROVAL_GATED_BROWSER_TOOLS: tuple[str, ...] = (
    "browser_click",
    "browser_hover",
    "browser_select_option",
    "browser_type",
)
SENSITIVE_ARG_KEYS: tuple[str, ...] = (
    "password",
    "passwd",
    "secret",
    "token",
    "jwt",
    "credential",
    "otp",
    "pin",
    "authorization",
    "api_key",
    "cookie",
)


@dataclass(frozen=True)
class MCPServerConfig:
    """Centralized configuration for launching the Playwright MCP stdio server."""

    command: str
    args: tuple[str, ...]
    server_name: str = PLAYWRIGHT_MCP_PACKAGE


def get_playwright_mcp_config() -> MCPServerConfig:
    """Build the Playwright MCP server configuration without hardcoded paths."""
    npx_executable = shutil.which("npx.cmd") or shutil.which("npx")
    if not npx_executable:
        raise FileNotFoundError(
            "Node.js `npx` executable was not found on PATH. Install Node.js before using Playwright MCP."
        )

    return MCPServerConfig(
        command=npx_executable,
        args=("--yes", PLAYWRIGHT_MCP_PACKAGE, "--headless", "--isolated"),
    )


def _build_stdio_params(config: MCPServerConfig) -> StdioServerParameters:
    """Convert MCPServerConfig into official SDK StdioServerParameters."""
    return StdioServerParameters(
        command=config.command,
        args=list(config.args),
    )


def _extract_text_content(call_result: Any) -> str:
    """Extract plain text content items from an MCP CallToolResult."""
    parts: list[str] = []
    for item in getattr(call_result, "content", []) or []:
        text = getattr(item, "text", None)
        if isinstance(text, str) and text.strip():
            parts.append(text.strip())
    combined = "\n".join(parts).strip()
    if len(combined) > MAX_PAGE_CONTENT_CHARS:
        return combined[:MAX_PAGE_CONTENT_CHARS] + "\n...[truncated]"
    return combined


def _get_tool_schema(tool: Any) -> dict[str, Any]:
    """Read a discovered MCP Tool's JSON input schema safely."""
    schema = getattr(tool, "input_schema", None)
    if isinstance(schema, dict):
        return schema
    return {}


def _find_matching_tool(
    tools: list[Any],
    preferred_names: tuple[str, ...],
    name_keywords: tuple[str, ...],
    required_param: str | None = None,
) -> Any | None:
    """Find a discovered MCP tool by exact name or keyword + schema inspection."""
    by_name = {tool.name: tool for tool in tools}
    for preferred in preferred_names:
        tool = by_name.get(preferred)
        if tool is not None:
            props = _get_tool_schema(tool).get("properties", {})
            if required_param is None or required_param in props:
                return tool

    for tool in tools:
        lower_name = tool.name.lower()
        if any(keyword in lower_name for keyword in name_keywords):
            props = _get_tool_schema(tool).get("properties", {})
            if required_param is None or required_param in props:
                return tool

    return None


def _run_coro_with_proactor_loop(coro_factory) -> Any:
    """
    Run an async MCP coroutine in a dedicated Windows ProactorEventLoop.

    Uvicorn `--reload` on Windows uses SelectorEventLoop, which does not support
    asyncio subprocesses required by `stdio_client`. Running inside a dedicated
    ProactorEventLoop ensures stdio MCP works reliably in all server modes.
    """
    if sys.platform == "win32":
        loop = asyncio.ProactorEventLoop()
    else:
        loop = asyncio.new_event_loop()

    try:
        asyncio.set_event_loop(loop)
        return loop.run_until_complete(coro_factory())
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            asyncio.set_event_loop(None)
            loop.close()


async def _discover_tools_async(config: MCPServerConfig) -> list[dict[str, Any]]:
    """Connect to Playwright MCP over stdio, initialize, and list available tools."""
    server_params = _build_stdio_params(config)
    logger.info("MCP connection starting (server: %s via stdio).", config.server_name)

    try:
        with open(os.devnull, "w", encoding="utf-8") as devnull:
            async with stdio_client(server_params, errlog=devnull) as (
                read_stream,
                write_stream,
            ):
                async with ClientSession(read_stream, write_stream) as session:
                    await asyncio.wait_for(
                        session.initialize(),
                        timeout=MCP_CONNECT_TIMEOUT_SECONDS,
                    )
                    logger.info("MCP connection successful.")

                    result = await asyncio.wait_for(
                        session.list_tools(),
                        timeout=MCP_CONNECT_TIMEOUT_SECONDS,
                    )
                    discovered = [
                        {
                            "name": tool.name,
                            "description": tool.description or "",
                            "input_schema": _get_tool_schema(tool),
                        }
                        for tool in result.tools
                    ]
                    logger.info(
                        "Available MCP tools discovered: %d tools.",
                        len(discovered),
                    )
                    return discovered
    finally:
        logger.info("MCP connection closed and server process cleaned up.")


async def _run_browser_test_async(config: MCPServerConfig) -> dict[str, Any]:
    """Connect to Playwright MCP, inspect tools, navigate to example.com, and read snapshot."""
    server_params = _build_stdio_params(config)
    logger.info("Browser test starting for %s.", CONTROLLED_TEST_URL)
    logger.info("MCP connection starting (server: %s via stdio).", config.server_name)

    try:
        with open(os.devnull, "w", encoding="utf-8") as devnull:
            async with stdio_client(server_params, errlog=devnull) as (
                read_stream,
                write_stream,
            ):
                async with ClientSession(read_stream, write_stream) as session:
                    await asyncio.wait_for(
                        session.initialize(),
                        timeout=MCP_CONNECT_TIMEOUT_SECONDS,
                    )
                    logger.info("MCP connection successful.")

                    tools_result = await asyncio.wait_for(
                        session.list_tools(),
                        timeout=MCP_CONNECT_TIMEOUT_SECONDS,
                    )
                    tools = tools_result.tools
                    logger.info("Available MCP tools discovered: %d tools.", len(tools))

                    nav_tool = _find_matching_tool(
                        tools,
                        preferred_names=("browser_navigate",),
                        name_keywords=("navigate",),
                        required_param="url",
                    )
                    inspect_tool = _find_matching_tool(
                        tools,
                        preferred_names=("browser_snapshot",),
                        name_keywords=("snapshot", "content", "text"),
                    )

                    if nav_tool is None or inspect_tool is None:
                        missing = []
                        if nav_tool is None:
                            missing.append("navigation")
                        if inspect_tool is None:
                            missing.append("page snapshot/inspection")
                        message = (
                            f"Required browser tool(s) not found in MCP discovery: {', '.join(missing)}."
                        )
                        logger.warning("Browser test failed: %s", message)
                        return {
                            "success": False,
                            "target_url": CONTROLLED_TEST_URL,
                            "navigation_tool": nav_tool.name if nav_tool else None,
                            "inspection_tool": inspect_tool.name if inspect_tool else None,
                            "discovered_tool_count": len(tools),
                            "page_content": "",
                            "message": message,
                        }

                    nav_result = await asyncio.wait_for(
                        session.call_tool(
                            nav_tool.name,
                            arguments={"url": CONTROLLED_TEST_URL},
                        ),
                        timeout=MCP_TOOL_TIMEOUT_SECONDS,
                    )
                    if getattr(nav_result, "is_error", False):
                        err_text = (
                            _extract_text_content(nav_result)
                            or "Navigation tool returned an error."
                        )
                        logger.warning("Browser navigation failed: %s", err_text)
                        return {
                            "success": False,
                            "target_url": CONTROLLED_TEST_URL,
                            "navigation_tool": nav_tool.name,
                            "inspection_tool": inspect_tool.name,
                            "discovered_tool_count": len(tools),
                            "page_content": err_text,
                            "message": "Browser navigation failed.",
                        }
                    logger.info(
                        "Browser navigation completed using '%s'.",
                        nav_tool.name,
                    )

                    inspect_args: dict[str, Any] = {}
                    required_fields = _get_tool_schema(inspect_tool).get("required", [])
                    if required_fields:
                        logger.warning(
                            "Inspection tool '%s' requires unexpected fields: %s",
                            inspect_tool.name,
                            required_fields,
                        )

                    snap_result = await asyncio.wait_for(
                        session.call_tool(inspect_tool.name, arguments=inspect_args),
                        timeout=MCP_TOOL_TIMEOUT_SECONDS,
                    )
                    page_content = _extract_text_content(snap_result)
                    is_error = bool(getattr(snap_result, "is_error", False))
                    success = (not is_error) and bool(page_content)

                    result_message = (
                        "Controlled browser test succeeded."
                        if success
                        else "Controlled browser test failed to read page content."
                    )
                    logger.info(
                        "Browser test result: success=%s (content length=%d chars).",
                        success,
                        len(page_content),
                    )

                    return {
                        "success": success,
                        "target_url": CONTROLLED_TEST_URL,
                        "navigation_tool": nav_tool.name,
                        "inspection_tool": inspect_tool.name,
                        "discovered_tool_count": len(tools),
                        "page_content": page_content,
                        "message": result_message,
                    }
    finally:
        logger.info("MCP connection closed and server process cleaned up.")


def list_playwright_mcp_tools() -> dict[str, Any]:
    """Synchronously connect to Playwright MCP and return discovered tool metadata."""
    config = get_playwright_mcp_config()
    tools = _run_coro_with_proactor_loop(lambda: _discover_tools_async(config))
    return {
        "server": config.server_name,
        "tool_count": len(tools),
        "tools": tools,
    }


def run_controlled_browser_test() -> dict[str, Any]:
    """Synchronously run the controlled Playwright MCP browser test against example.com."""
    config = get_playwright_mcp_config()
    return _run_coro_with_proactor_loop(lambda: _run_browser_test_async(config))


def run_async_with_mcp_loop(coro_factory) -> Any:
    """Run an async workflow using the Windows-safe ProactorEventLoop helper."""
    return _run_coro_with_proactor_loop(coro_factory)


def validate_safe_url(raw_url: str) -> str:
    """Allow only http/https URLs for browser navigation."""
    url = (raw_url or "").strip()
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(
            "Only valid http:// or https:// URLs are allowed for browser navigation."
        )
    return url


def validate_allowed_tool_call(
    tool_name: str,
    arguments: dict[str, Any] | None,
    discovered_tools: dict[str, dict[str, Any]],
    *,
    allow_approval_gated: bool = False,
) -> dict[str, Any]:
    """
    Validate a requested MCP tool call against the strict allowlist and schema.

    Raises PermissionError if the tool is not allowlisted, and ValueError if the
    tool was not discovered or its arguments fail schema/URL validation.
    """
    permitted_tools = (
        ALLOWED_BROWSER_TOOLS + APPROVAL_GATED_BROWSER_TOOLS
        if allow_approval_gated
        else ALLOWED_BROWSER_TOOLS
    )
    if tool_name not in permitted_tools:
        raise PermissionError(
            f"Tool '{tool_name}' is outside the permitted browser allowlist and cannot run automatically."
        )

    tool_info = discovered_tools.get(tool_name)
    if tool_info is None:
        raise ValueError(
            f"Tool '{tool_name}' was not found in discovered MCP tools."
        )

    args = dict(arguments or {})
    schema = tool_info.get("input_schema") or {}
    properties = schema.get("properties") or {}
    required = schema.get("required") or []

    for req_field in required:
        if req_field not in args or args[req_field] in (None, ""):
            raise ValueError(
                f"Missing required argument '{req_field}' for MCP tool '{tool_name}'."
            )

    cleaned_args = {key: value for key, value in args.items() if key in properties}

    if tool_name == "browser_navigate":
        cleaned_args["url"] = validate_safe_url(str(cleaned_args.get("url", "")))
    elif tool_name == "browser_press_key":
        key_val = str(cleaned_args.get("key", "")).strip()
        if key_val not in ALLOWED_SCROLL_KEYS:
            raise PermissionError(
                f"Key '{key_val}' is not permitted automatically; only scroll/navigation keys are allowed."
            )
    elif tool_name == "browser_type":
        element_desc = str(cleaned_args.get("element", "")).lower()
        ref_desc = str(cleaned_args.get("ref", "")).lower()
        text_val = str(cleaned_args.get("text", "")).lower()
        for sensitive in SENSITIVE_ARG_KEYS:
            if sensitive in element_desc or sensitive in ref_desc or f"{sensitive}=" in text_val:
                raise PermissionError(
                    "Typing credentials, passwords, or sensitive tokens into browser fields is strictly blocked."
                )

    return cleaned_args


def sanitize_arguments_for_storage(arguments: dict[str, Any] | None) -> dict[str, Any]:
    """Redact any secret-like fields before storing action arguments in PostgreSQL."""
    if not isinstance(arguments, dict):
        return {}
    sanitized: dict[str, Any] = {}
    for key, value in arguments.items():
        lowered = str(key).lower()
        if any(sensitive in lowered for sensitive in SENSITIVE_ARG_KEYS):
            sanitized[key] = "[REDACTED]"
        else:
            sanitized[key] = value
    return sanitized


class PlaywrightMCPSession:
    """
    Async context manager keeping a single Playwright MCP stdio session open
    across multiple safe tool calls for one task execution.
    """

    def __init__(self, config: MCPServerConfig | None = None):
        self.config = config or get_playwright_mcp_config()
        self._devnull = None
        self._stdio_cm = None
        self._session_cm = None
        self.session: ClientSession | None = None
        self.discovered_tools: dict[str, dict[str, Any]] = {}
        self.has_navigated: bool = False

    async def __aenter__(self) -> "PlaywrightMCPSession":
        server_params = _build_stdio_params(self.config)
        logger.info(
            "MCP connection starting (server: %s via stdio).",
            self.config.server_name,
        )
        self._devnull = open(os.devnull, "w", encoding="utf-8")
        self._stdio_cm = stdio_client(server_params, errlog=self._devnull)
        read_stream, write_stream = await self._stdio_cm.__aenter__()

        self._session_cm = ClientSession(read_stream, write_stream)
        self.session = await self._session_cm.__aenter__()
        await asyncio.wait_for(
            self.session.initialize(),
            timeout=MCP_CONNECT_TIMEOUT_SECONDS,
        )
        logger.info("MCP connection successful.")

        tools_result = await asyncio.wait_for(
            self.session.list_tools(),
            timeout=MCP_CONNECT_TIMEOUT_SECONDS,
        )
        self.discovered_tools = {
            tool.name: {
                "name": tool.name,
                "description": tool.description or "",
                "input_schema": _get_tool_schema(tool),
            }
            for tool in tools_result.tools
        }
        logger.info(
            "Available MCP tools discovered: %d tools (allowlisted: %s).",
            len(self.discovered_tools),
            ", ".join(self.get_allowed_tool_names()),
        )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        try:
            if self._session_cm is not None:
                await self._session_cm.__aexit__(exc_type, exc_val, exc_tb)
        finally:
            try:
                if self._stdio_cm is not None:
                    await self._stdio_cm.__aexit__(exc_type, exc_val, exc_tb)
            finally:
                if self._devnull is not None:
                    self._devnull.close()
                logger.info("MCP connection closed and server process cleaned up.")

    def get_allowed_tool_names(self) -> list[str]:
        """Return allowlisted tool names that were actually discovered on the server."""
        return [
            name for name in ALLOWED_BROWSER_TOOLS if name in self.discovered_tools
        ]

    def get_allowed_tools(self) -> list[dict[str, Any]]:
        """Return metadata and schemas for discovered allowlisted browser tools."""
        return [
            self.discovered_tools[name]
            for name in ALLOWED_BROWSER_TOOLS
            if name in self.discovered_tools
        ]

    def get_approval_gated_tools(self) -> list[dict[str, Any]]:
        """Return metadata for interactive tools that always require human approval."""
        return [
            self.discovered_tools[name]
            for name in APPROVAL_GATED_BROWSER_TOOLS
            if name in self.discovered_tools
        ]

    async def call_allowed_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate and execute one allowlisted read-only browser tool over MCP."""
        return await self._execute_validated_tool(
            tool_name,
            arguments,
            allow_approval_gated=False,
        )

    async def call_approved_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Validate and execute a browser tool ONLY after explicit DB-verified user approval."""
        return await self._execute_validated_tool(
            tool_name,
            arguments,
            allow_approval_gated=True,
        )

    async def _execute_validated_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None,
        *,
        allow_approval_gated: bool,
    ) -> dict[str, Any]:
        """Shared validated MCP tool execution helper."""
        if self.session is None:
            raise RuntimeError("MCP session is not initialized.")

        cleaned_args = validate_allowed_tool_call(
            tool_name,
            arguments,
            self.discovered_tools,
            allow_approval_gated=allow_approval_gated,
        )
        logger.info("MCP tool called: %s", tool_name)

        result = await asyncio.wait_for(
            self.session.call_tool(tool_name, arguments=cleaned_args),
            timeout=MCP_TOOL_TIMEOUT_SECONDS,
        )
        content = _extract_text_content(result)
        is_error = bool(getattr(result, "is_error", False))
        if tool_name == "browser_navigate" and not is_error:
            self.has_navigated = True
        logger.info(
            "Browser observation received from '%s' (is_error=%s, length=%d chars).",
            tool_name,
            is_error,
            len(content),
        )
        return {
            "tool_name": tool_name,
            "arguments": cleaned_args,
            "success": (not is_error) and bool(content),
            "is_error": is_error,
            "content": content,
        }
