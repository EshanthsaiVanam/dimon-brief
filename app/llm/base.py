"""LLM provider abstraction.

Providers implement one method: structured JSON completion validated by a
Pydantic model. Guarantees enforced here, not per-provider:

- Redaction check: prompts containing likely secrets are refused outright.
- Retries: malformed structured output is retried a bounded number of times.
- Token accounting: every call reports usage to a shared tracker.
- Concurrency: a semaphore bounds parallel provider calls.
"""

from __future__ import annotations

import asyncio
import json
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, TypeVar

from pydantic import BaseModel, ValidationError

from app.security.redaction import contains_likely_secret

if TYPE_CHECKING:  # claude_errors imports LLMError from here at runtime.
    from app.llm.claude_errors import ClaudeErrorCategory

logger = logging.getLogger(__name__)

M = TypeVar("M", bound=BaseModel)

# Approximate blended $/1M tokens for cost accounting (documentation-level estimate).
_APPROX_COST_PER_M_INPUT = 3.0
_APPROX_COST_PER_M_OUTPUT = 15.0


class LLMError(Exception):
    """Provider failure after retries, or refused unsafe payload."""


def safe_error_label(exc: Exception | None) -> str:
    """A one-line reason fit for a log line, a run event, or the run report.

    Only a CLASSIFIED provider error contributes text: its category and
    `safe_message` are already redacted and truncated at the classifier.
    Everything else is named by exception TYPE alone — arbitrary exception
    text can carry prompt fragments, article body, or paths, and is never
    safe to persist.
    """
    if exc is None:
        return "unknown"
    category = getattr(exc, "category", None)
    safe = getattr(exc, "safe_message", "")
    if category is not None:
        return (f"{category}: {safe}" if safe else str(category))[:300]
    # No category: the type names it. A wrapper may still carry a safe_message
    # naming the cause it wrapped (see the retries-exhausted error below).
    return (f"{type(exc).__name__}: {safe}" if safe else type(exc).__name__)[:300]


class LLMRetriesExhausted(LLMError):
    """Every retry failed. Carries the last classified cause forward.

    Without it a merely RETRYABLE provider failure — a crashed subprocess, a
    timeout, an empty response — arrived at the pipeline anonymous and reached
    the run report as the bare words "LLM failure". Auth and usage-limit
    errors never take this path: they are non-retryable and re-raised intact.

    `safe_message` is always already redacted and truncated by whoever
    classified it, or is a bare exception type name — never raw stderr,
    prompt, or article text.
    """

    def __init__(
        self,
        message: str,
        category: ClaudeErrorCategory | None = None,
        safe_message: str = "",
    ) -> None:
        super().__init__(message)
        self.category = category
        self.safe_message = safe_message


class PayloadRejectedError(LLMError):
    """Prompt contained likely secrets and was never sent."""


@dataclass
class TokenUsage:
    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def approx_cost_usd(self) -> float:
        return round(
            self.input_tokens / 1e6 * _APPROX_COST_PER_M_INPUT
            + self.output_tokens / 1e6 * _APPROX_COST_PER_M_OUTPUT,
            4,
        )


@dataclass
class UsageTracker:
    """Aggregates token usage, cache hits, and batch failures across a run.

    ``billing_type`` distinguishes metered API usage from subscription-based
    CLI usage: subscription calls report an API cost of 0 — never a fabricated
    dollar amount.
    """

    calls: int = 0
    cache_hits: int = 0
    failed_batches: int = 0
    billing_type: str = "api"
    usage: TokenUsage = field(default_factory=TokenUsage)

    def record(self, usage: TokenUsage) -> None:
        self.calls += 1
        self.usage.input_tokens += usage.input_tokens
        self.usage.output_tokens += usage.output_tokens

    def record_cache_hit(self) -> None:
        self.cache_hits += 1

    def record_failed_batch(self) -> None:
        self.failed_batches += 1

    def summary(self) -> dict[str, object]:
        subscription = self.billing_type in ("subscription_cli", "none")
        return {
            "llm_calls": self.calls,
            "cache_hits": self.cache_hits,
            "failed_batches": self.failed_batches,
            "billing_type": self.billing_type,
            "input_tokens": self.usage.input_tokens,
            "output_tokens": self.usage.output_tokens,
            "approx_cost_usd": 0.0 if subscription else self.usage.approx_cost_usd,
        }


def extract_json_block(text: str) -> str:
    """Pull the first JSON object out of a model response (tolerates fences)."""
    text = text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        lines = [ln for ln in lines if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError("no JSON object in response")
    return text[start : end + 1]


class LLMProvider(ABC):
    """Base class for Claude CLI / Anthropic / OpenAI / mock providers."""

    name: str = "base"
    model: str = ""
    # Providers that prefer multi-item batched prompts (e.g. the Claude CLI
    # provider, where each invocation is a whole subprocess) set this True.
    supports_batching: bool = False

    def __init__(self, max_concurrency: int = 4, timeout_seconds: float = 120.0) -> None:
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self.timeout_seconds = timeout_seconds
        self.tracker = UsageTracker()

    def model_for(self, task: str) -> str:
        """Model used for *task*. Providers with per-task routing override this;
        the returned name must also be folded into cache keys by callers."""
        return self.model

    @abstractmethod
    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        """Provider-specific raw completion. Returns (text, usage).

        ``schema_json`` is the JSON Schema for the expected structured output;
        providers with native schema enforcement (Claude CLI ``--json-schema``)
        use it, others may ignore it — the schema is always also embedded in
        the system message and validation always happens here in the base.
        ``model`` overrides the provider default for this single call.
        """

    async def complete_structured(
        self,
        schema: type[M],
        system: str,
        prompt: str,
        max_tokens: int = 2000,
        max_attempts: int = 3,
        model: str | None = None,
    ) -> M:
        """Structured completion validated against *schema*, with bounded retries."""
        if contains_likely_secret(system) or contains_likely_secret(prompt):
            raise PayloadRejectedError("prompt rejected: likely secret detected in payload")

        schema_hint = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        full_system = (
            f"{system}\n\nRespond with a single JSON object matching this JSON Schema. "
            f"No prose, no markdown fences.\nSchema: {schema_hint}"
        )
        last_error: Exception | None = None
        for attempt in range(1, max_attempts + 1):
            async with self._semaphore:
                try:
                    text, usage = await asyncio.wait_for(
                        self._complete_text(full_system, prompt, max_tokens, schema_hint, model),
                        timeout=self.timeout_seconds,
                    )
                except TimeoutError as exc:
                    last_error = exc
                    logger.warning("llm timeout (attempt %d/%d)", attempt, max_attempts)
                    continue
                except Exception as exc:
                    # Auth/usage-limit/capability failures cannot succeed on
                    # retry — surface them immediately instead of burning
                    # attempts (and subscription allowance).
                    if getattr(exc, "retryable", True) is False:
                        raise
                    last_error = exc
                    logger.warning(
                        "llm provider error (attempt %d/%d): %s",
                        attempt,
                        max_attempts,
                        safe_error_label(exc),
                    )
                    continue
            self.tracker.record(usage)
            try:
                return schema.model_validate_json(extract_json_block(text))
            except (ValidationError, ValueError) as exc:
                last_error = exc
                prompt = (
                    f"{prompt}\n\nYour previous response was not valid JSON for the schema "
                    f"({type(exc).__name__}). Return ONLY a corrected JSON object."
                )
        # Carry the classified cause forward. Retries used to flatten every
        # RETRYABLE provider failure into a bare "failed after N attempts":
        # auth and usage-limit errors re-raise above untouched, but a process
        # failure, timeout or empty response arrived at the pipeline nameless,
        # and reached the run report as the useless words "LLM failure". That
        # is why the 2026-08-10 outage could not be diagnosed afterwards.
        # Note: nothing reaching here is ever provider_unavailable — those
        # categories are all non-retryable and re-raised above — so the
        # caller's availability logic is deliberately left untouched.
        last_label = safe_error_label(last_error)
        category = getattr(last_error, "category", None)
        raise LLMRetriesExhausted(
            f"structured completion failed after {max_attempts} attempts; last error: {last_label}",
            category=category,
            # Unclassified causes keep only their TYPE, which still beats
            # reporting nothing but the wrapper's own name.
            safe_message=getattr(last_error, "safe_message", "") if category else last_label,
        ) from last_error
