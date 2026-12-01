"""Secret redaction for logs, errors, and outbound LLM payloads.

Two layers of defense:
1. Known secret values (from Settings) are replaced wherever they appear.
2. Pattern-based redaction catches likely secrets (API keys, bearer tokens,
   cookies, password fields) even when the value is not registered.
"""

from __future__ import annotations

import logging
import re

REDACTED = "[REDACTED]"

_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"sk-ant-[A-Za-z0-9_-]{10,}"),
    re.compile(r"sk-[A-Za-z0-9_-]{20,}"),
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-+/=]{16,}"),
    re.compile(r"(?i)(authorization|proxy-authorization)\s*[:=]\s*\S+"),
    re.compile(r"(?i)(cookie|set-cookie)\s*[:=]\s*\S[^\r\n]*"),
    re.compile(
        r"(?i)(api[_-]?key|apikey|password|passwd|secret|token)\s*[\"']?\s*[:=]\s*[\"']?[^\s\"',;]{6,}"
    ),
    re.compile(r"(?i)aws_secret_access_key\s*=\s*\S+"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
]

_registered_secrets: list[str] = []


def register_secrets(values: list[str]) -> None:
    """Register known secret values (e.g. from Settings) for exact-match redaction."""
    global _registered_secrets
    merged = set(_registered_secrets) | {v for v in values if v and len(v) >= 4}
    _registered_secrets = sorted(merged, key=len, reverse=True)


def clear_registered_secrets() -> None:
    global _registered_secrets
    _registered_secrets = []


def redact(text: str) -> str:
    """Redact registered secret values and likely-secret patterns from *text*."""
    if not text:
        return text
    for value in _registered_secrets:
        if value in text:
            text = text.replace(value, REDACTED)
    for pattern in _PATTERNS:
        text = pattern.sub(REDACTED, text)
    return text


def contains_likely_secret(text: str) -> bool:
    """True if *text* contains a registered secret or matches a secret pattern."""
    if not text:
        return False
    if any(v in text for v in _registered_secrets):
        return True
    return any(p.search(text) for p in _PATTERNS)


class RedactionFilter(logging.Filter):
    """Logging filter that redacts secrets from every record."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        cleaned = redact(message)
        if cleaned != message:
            record.msg = cleaned
            record.args = ()
        return True


def safe_error_message(exc: BaseException, limit: int = 300) -> str:
    """A short, redacted, single-line description of an exception."""
    text = f"{type(exc).__name__}: {exc}"
    text = " ".join(text.split())
    return redact(text)[:limit]
