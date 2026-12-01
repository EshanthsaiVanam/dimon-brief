"""Doctor checks for the Claude Code CLI provider.

Reports installation, capabilities, sanitized authentication status, runtime
isolation, and (optionally) one tiny live invocation. Never prints tokens,
credential paths, email addresses, or org identifiers, and never inspects
Claude credential storage.
"""

from __future__ import annotations

from pydantic import BaseModel

from app.config import PROJECT_ROOT, Settings
from app.llm.claude_capabilities import (
    detect_capabilities,
    get_auth_status,
    resolve_claude_binary,
)
from app.llm.claude_cli import ClaudeCLIProvider, runtime_workspace_root
from app.llm.claude_errors import ClaudeCLIError


class _PingResult(BaseModel):
    ok: bool
    word: str = ""


def _flag(value: bool, ok: str = "Supported", bad: str = "NOT supported") -> str:
    return ok if value else bad


async def claude_doctor_report(settings: Settings, run_live_test: bool) -> tuple[list[str], int]:
    """Return (printable lines, problem count) for the doctor command."""
    lines: list[str] = []
    problems = 0

    try:
        resolve_claude_binary(settings.claude_binary)
        lines.append("[ok] Claude Code installed: Yes (executable resolved)")
    except ClaudeCLIError:
        lines.append(
            "[!!] Claude Code installed: No — install with "
            "'npm install -g @anthropic-ai/claude-code', then run 'claude' to sign in"
        )
        return lines, 1

    try:
        caps = await detect_capabilities(settings.claude_binary)
    except ClaudeCLIError as exc:
        lines.append(f"[!!] Claude capability detection failed: {exc.safe_message}")
        return lines, 1

    lines.append(f"[ok] Claude version: {caps.version}")
    lines.append(
        f"[{'ok' if caps.supports_print_mode else '!!'}] Noninteractive mode: {_flag(caps.supports_print_mode)}"
    )
    lines.append(
        f"[{'ok' if caps.supports_json_output else '!!'}] Structured JSON: {_flag(caps.supports_json_output)}"
    )
    lines.append(
        f"[{'ok' if caps.supports_json_schema else '--'}] JSON Schema: "
        f"{'Supported' if caps.supports_json_schema else 'Fallback (prompt-embedded schema)'}"
    )
    lines.append(
        f"[{'ok' if caps.supports_no_session_persistence else '--'}] "
        f"No-session persistence: {_flag(caps.supports_no_session_persistence)}"
    )
    lines.append(
        f"[{'ok' if caps.supports_tool_restrictions else '!!'}] "
        f"Tool restriction: {_flag(caps.supports_tool_restrictions)}"
    )
    if not (
        caps.supports_print_mode and caps.supports_json_output and caps.supports_tool_restrictions
    ):
        problems += 1
        lines.append("[!!] Installed CLI is too old for safe runtime use — run: claude update")

    auth = await get_auth_status(settings.claude_binary)
    if not auth.available:
        lines.append("[--] Authentication status: not exposed by this CLI version")
    elif auth.logged_in:
        subscription = auth.subscription_type or "unknown plan"
        lines.append(f"[ok] Authentication status: logged in ({subscription} subscription)")
    else:
        lines.append("[!!] Authentication status: NOT logged in — run 'claude' and sign in")
        problems += 1

    lines.append(f"[ok] Configured model: {settings.claude_model or 'Claude Code default'}")
    lines.append(f"[ok] API fallback enabled: {'Yes' if settings.enable_api_providers else 'No'}")

    workspace_root = runtime_workspace_root(settings)
    inside_repo_sources = any(
        (PROJECT_ROOT / marker) == workspace_root or marker in workspace_root.parts
        for marker in (".git", "app")
    )
    lines.append(
        f"[{'ok' if not inside_repo_sources else '!!'}] Runtime working directory isolated: "
        f"{'Yes' if not inside_repo_sources else 'NO'} (data/temp/claude-runtime/workspaces)"
    )

    if not run_live_test:
        lines.append("[--] Test invocation: skipped (--skip-live-claude-test)")
        return lines, problems

    # One extremely small live invocation (uses a trivial amount of allowance).
    try:
        provider = ClaudeCLIProvider(settings)
        result = await provider.complete_structured(
            _PingResult,
            "Return only the requested JSON object.",
            'Respond with {"ok": true, "word": "ready"}.',
            max_tokens=50,
            max_attempts=2,
        )
        if result.ok:
            lines.append("[ok] Test invocation: Successful")
        else:
            lines.append("[!!] Test invocation: responded but with unexpected content")
            problems += 1
    except ClaudeCLIError as exc:
        lines.append(f"[!!] Test invocation failed ({exc.category.value}): {exc.safe_message}")
        problems += 1
    except Exception as exc:
        lines.append(f"[!!] Test invocation failed: {type(exc).__name__}")
        problems += 1
    return lines, problems
