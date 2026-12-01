"""Claude Code CLI capability detection.

Inspects the locally installed CLI (`--version`, `--help`, `auth --help`)
instead of assuming flags. Results are cached for the process lifetime.

Never reads Claude credential storage; authentication status comes only from
the officially exposed `claude auth status` command, and the retained result
is sanitized to {logged_in, subscription_type} — never email, org, or tokens.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil

from pydantic import BaseModel

from app.llm.claude_errors import ClaudeCLIError, ClaudeErrorCategory

logger = logging.getLogger(__name__)

_HELP_TIMEOUT = 30.0


class ClaudeCLICapabilities(BaseModel):
    version: str = ""
    binary_path: str = ""
    supports_print_mode: bool = False
    supports_json_output: bool = False
    supports_json_schema: bool = False
    supports_no_session_persistence: bool = False
    supports_model_selection: bool = False
    supports_tools_flag: bool = False
    supports_disallowed_tools: bool = False
    supports_setting_sources: bool = False
    supports_system_prompt: bool = False
    supports_disable_slash_commands: bool = False
    supports_auth_status: bool = False

    @property
    def supports_tool_restrictions(self) -> bool:
        return self.supports_tools_flag or self.supports_disallowed_tools

    @property
    def usable(self) -> bool:
        """Minimum bar for safe noninteractive structured use."""
        return self.supports_print_mode and self.supports_json_output


class SanitizedAuthStatus(BaseModel):
    """The ONLY authentication data this application ever retains."""

    available: bool = False
    logged_in: bool = False
    subscription_type: str = ""


_capabilities_cache: ClaudeCLICapabilities | None = None
_auth_cache: SanitizedAuthStatus | None = None


def clear_capability_cache() -> None:
    global _capabilities_cache, _auth_cache
    _capabilities_cache = None
    _auth_cache = None


def resolve_claude_binary(configured: str) -> str:
    """Resolve the claude executable safely (PATH, .cmd/.exe on Windows).

    Returns an absolute path, or raises CLAUDE_NOT_INSTALLED. Never invoked
    through a shell, so the resolved path is used verbatim.
    """
    resolved = shutil.which(configured)
    if resolved is None and not configured.lower().endswith((".cmd", ".exe", ".bat")):
        for ext in (".cmd", ".exe", ".bat"):
            resolved = shutil.which(configured + ext)
            if resolved:
                break
    if resolved is None:
        raise ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_NOT_INSTALLED,
            f"could not resolve Claude executable '{configured}' on PATH; "
            "install Claude Code (npm install -g @anthropic-ai/claude-code) and sign in",
        )
    return resolved


async def _run_quick(binary: str, args: list[str]) -> tuple[int, str]:
    """Run a fast local CLI command (--version/--help/auth status)."""
    process = await asyncio.create_subprocess_exec(
        binary,
        *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=_HELP_TIMEOUT)
    except TimeoutError:
        process.kill()
        await process.wait()
        raise ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_TIMEOUT, f"'claude {args[0]}' did not respond"
        ) from None
    return process.returncode or 0, stdout.decode("utf-8", errors="replace")[:100_000]


def _parse_help(version: str, binary: str, help_text: str, auth_help: str) -> ClaudeCLICapabilities:
    def has(flag: str) -> bool:
        return flag in help_text

    return ClaudeCLICapabilities(
        version=version,
        binary_path=binary,
        supports_print_mode=has("--print"),
        supports_json_output=has("--output-format"),
        supports_json_schema=has("--json-schema"),
        supports_no_session_persistence=has("--no-session-persistence"),
        supports_model_selection=has("--model"),
        supports_tools_flag=has("--tools"),
        supports_disallowed_tools=has("--disallowedTools") or has("--disallowed-tools"),
        supports_setting_sources=has("--setting-sources"),
        supports_system_prompt=has("--system-prompt"),
        supports_disable_slash_commands=has("--disable-slash-commands"),
        supports_auth_status="status" in auth_help,
    )


async def detect_capabilities(configured_binary: str = "claude") -> ClaudeCLICapabilities:
    """Detect and cache the installed CLI's capabilities."""
    global _capabilities_cache
    if _capabilities_cache is not None:
        return _capabilities_cache

    binary = resolve_claude_binary(configured_binary)
    code, version_out = await _run_quick(binary, ["--version"])
    if code != 0:
        raise ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_PROCESS_FAILED,
            f"'claude --version' failed with exit code {code}",
        )
    version = version_out.strip().splitlines()[0] if version_out.strip() else "unknown"

    _, help_out = await _run_quick(binary, ["--help"])
    auth_help = ""
    if "auth" in help_out:
        try:
            _, auth_help = await _run_quick(binary, ["auth", "--help"])
        except ClaudeCLIError:
            auth_help = ""

    caps = _parse_help(version, binary, help_out, auth_help)
    logger.info(
        "claude cli detected: version=%s print=%s json=%s schema=%s tools=%s",
        caps.version,
        caps.supports_print_mode,
        caps.supports_json_output,
        caps.supports_json_schema,
        caps.supports_tool_restrictions,
    )
    _capabilities_cache = caps
    return caps


async def get_auth_status(configured_binary: str = "claude") -> SanitizedAuthStatus:
    """Sanitized authentication status via the official `auth status` command.

    Retains ONLY logged_in + subscription_type. The raw output (which may
    contain an email address and org identifiers) is parsed and discarded —
    never logged, stored, or displayed.
    """
    global _auth_cache
    if _auth_cache is not None:
        return _auth_cache

    caps = await detect_capabilities(configured_binary)
    if not caps.supports_auth_status:
        _auth_cache = SanitizedAuthStatus(available=False)
        return _auth_cache
    try:
        code, out = await _run_quick(caps.binary_path, ["auth", "status"])
    except ClaudeCLIError:
        _auth_cache = SanitizedAuthStatus(available=False)
        return _auth_cache

    logged_in = False
    subscription = ""
    try:
        start = out.find("{")
        end = out.rfind("}")
        if start != -1 and end > start:
            data = json.loads(out[start : end + 1])
            logged_in = bool(data.get("loggedIn", False))
            subscription = str(data.get("subscriptionType", "") or "")
    except (json.JSONDecodeError, TypeError):
        logged_in = code == 0
    _auth_cache = SanitizedAuthStatus(
        available=True, logged_in=logged_in, subscription_type=subscription
    )
    return _auth_cache
