"""Claude CLI failure classification.

Multi-signal classification (exit code, stderr/stdout patterns, timeout state,
missing executable) — never a single fragile string match. Stored messages are
always redacted and truncated; raw stderr is never persisted.
"""

from __future__ import annotations

import re
from enum import StrEnum

from app.llm.base import LLMError
from app.security.redaction import redact


class ClaudeErrorCategory(StrEnum):
    CLAUDE_NOT_INSTALLED = "CLAUDE_NOT_INSTALLED"
    CLAUDE_AUTH_REQUIRED = "CLAUDE_AUTH_REQUIRED"
    CLAUDE_SUBSCRIPTION_UNAVAILABLE = "CLAUDE_SUBSCRIPTION_UNAVAILABLE"
    CLAUDE_USAGE_LIMIT_REACHED = "CLAUDE_USAGE_LIMIT_REACHED"
    CLAUDE_CAPABILITY_UNSUPPORTED = "CLAUDE_CAPABILITY_UNSUPPORTED"
    CLAUDE_TIMEOUT = "CLAUDE_TIMEOUT"
    CLAUDE_PROCESS_FAILED = "CLAUDE_PROCESS_FAILED"
    CLAUDE_INVALID_OUTPUT = "CLAUDE_INVALID_OUTPUT"
    CLAUDE_OUTPUT_SCHEMA_FAILED = "CLAUDE_OUTPUT_SCHEMA_FAILED"
    CLAUDE_CANCELLED = "CLAUDE_CANCELLED"
    CLAUDE_TEMP_STORAGE_FAILED = "CLAUDE_TEMP_STORAGE_FAILED"


# Categories where retrying the same call cannot help.
_NON_RETRYABLE = frozenset(
    {
        ClaudeErrorCategory.CLAUDE_NOT_INSTALLED,
        ClaudeErrorCategory.CLAUDE_AUTH_REQUIRED,
        ClaudeErrorCategory.CLAUDE_SUBSCRIPTION_UNAVAILABLE,
        ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED,
        ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED,
        ClaudeErrorCategory.CLAUDE_CANCELLED,
        ClaudeErrorCategory.CLAUDE_TEMP_STORAGE_FAILED,
    }
)

# Categories that mean "Claude is unavailable for the rest of this run" —
# the pipeline switches to degraded-brief mode (never a paid-API fallback).
_PROVIDER_UNAVAILABLE = frozenset(
    {
        ClaudeErrorCategory.CLAUDE_NOT_INSTALLED,
        ClaudeErrorCategory.CLAUDE_AUTH_REQUIRED,
        ClaudeErrorCategory.CLAUDE_SUBSCRIPTION_UNAVAILABLE,
        ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED,
        ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED,
    }
)


class ClaudeCLIError(LLMError):
    """A classified Claude CLI failure with retry/availability semantics."""

    def __init__(self, category: ClaudeErrorCategory, safe_message: str) -> None:
        # safe_message must already be sanitized by the classifier.
        super().__init__(f"{category.value}: {safe_message}")
        self.category = category
        self.safe_message = safe_message
        self.retryable = category not in _NON_RETRYABLE
        self.provider_unavailable = category in _PROVIDER_UNAVAILABLE


# Pattern groups — several representative phrasings each, case-insensitive.
_AUTH_PATTERNS = re.compile(
    r"(?i)(not\s+logged\s+in|please\s+(run\s+)?/?log\s?in|authentication[_\s-]*(required|failed|error)|"
    r"invalid\s+(session|credentials)|unauthorized|log\s?in\s+to\s+continue|oauth\s+token.{0,30}(expired|revoked)|"
    r"credential.{0,30}(expired|invalid))"
)
_USAGE_LIMIT_PATTERNS = re.compile(
    r"(?i)(usage\s+limit|rate\s+limit|limit\s+(reached|exceeded)|out\s+of\s+(usage|quota)|"
    r"quota\s+exceeded|too\s+many\s+requests|429|5-?hour\s+limit|weekly\s+limit|"
    r"try\s+again\s+(at|in|later).{0,40}limit|upgrade\s+to\s+continue)"
)
_SUBSCRIPTION_PATTERNS = re.compile(
    r"(?i)(subscription\s+(expired|inactive|required|unavailable)|no\s+active\s+subscription|"
    r"plan\s+does\s+not\s+include|billing\s+issue|payment\s+required|402)"
)
_CAPABILITY_PATTERNS = re.compile(
    r"(?i)(unknown\s+(option|argument|flag)|unrecognized\s+(option|argument)|"
    r"invalid\s+option|error:\s+option\s+.{0,60}\s+argument)"
)
_OVERLOAD_PATTERNS = re.compile(r"(?i)(overloaded|server\s+error|internal\s+error|503|529)")


def _sanitize(text: str, limit: int = 200) -> str:
    """Redact secrets and collapse the tail of stderr into one safe line."""
    text = " ".join((text or "").split())
    return redact(text)[:limit]


def classify_failure(
    *,
    exit_code: int | None,
    stderr_tail: str = "",
    stdout_head: str = "",
    timed_out: bool = False,
    executable_missing: bool = False,
    cancelled: bool = False,
) -> ClaudeCLIError:
    """Classify a failed CLI invocation into a safe error category."""
    probe = f"{stderr_tail}\n{stdout_head}"
    safe = _sanitize(stderr_tail or stdout_head or f"exit code {exit_code}")

    if cancelled:
        return ClaudeCLIError(ClaudeErrorCategory.CLAUDE_CANCELLED, "invocation cancelled")
    if executable_missing:
        return ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_NOT_INSTALLED,
            "claude executable not found on PATH; install Claude Code and sign in",
        )
    if timed_out:
        return ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_TIMEOUT, "invocation exceeded the configured timeout"
        )
    if _USAGE_LIMIT_PATTERNS.search(probe):
        return ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED,
            "Claude subscription usage limit reached; runs resume when the limit resets",
        )
    if _AUTH_PATTERNS.search(probe):
        return ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_AUTH_REQUIRED,
            "Claude Code is not authenticated; run 'claude' and sign in, or 'claude auth login'",
        )
    if _SUBSCRIPTION_PATTERNS.search(probe):
        return ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_SUBSCRIPTION_UNAVAILABLE,
            "Claude subscription unavailable; check your plan status",
        )
    if _CAPABILITY_PATTERNS.search(probe):
        return ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED,
            f"installed Claude CLI rejected a required option: {safe}",
        )
    if _OVERLOAD_PATTERNS.search(probe):
        # Transient server-side problem: retryable process failure.
        return ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_PROCESS_FAILED, f"transient Claude service error: {safe}"
        )
    return ClaudeCLIError(
        ClaudeErrorCategory.CLAUDE_PROCESS_FAILED,
        f"claude exited with code {exit_code}: {safe}",
    )
