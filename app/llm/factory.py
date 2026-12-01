"""Provider selection from configuration."""

from __future__ import annotations

from app.config import Settings
from app.llm.base import LLMError, LLMProvider
from app.llm.mock import MockProvider


def get_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "claude_cli":
        from app.llm.claude_cli import ClaudeCLIProvider

        return ClaudeCLIProvider(settings)
    if settings.llm_provider == "mock":
        return MockProvider()
    if settings.llm_provider == "offline":
        from app.llm.offline import OfflineProvider

        return OfflineProvider()
    # Metered API providers are an explicitly opted-in advanced path. There is
    # no automatic fallback between claude_cli and these providers.
    if settings.llm_provider in ("anthropic", "openai") and not settings.enable_api_providers:
        raise LLMError(
            f"LLM_PROVIDER={settings.llm_provider} requires ENABLE_API_PROVIDERS=true "
            "(metered API billing). The default subscription provider is "
            "LLM_PROVIDER=claude_cli, which needs no API key."
        )
    if settings.llm_provider == "anthropic":
        key = settings.anthropic_api_key.get_secret_value()
        if not key:
            raise LLMError(
                "LLM_PROVIDER=anthropic but ANTHROPIC_API_KEY is empty. "
                "Set it in .env or use LLM_PROVIDER=claude_cli (no API key needed)."
            )
        from app.llm.anthropic_provider import AnthropicProvider

        return AnthropicProvider(
            api_key=key,
            model=settings.resolved_anthropic_model,
            max_concurrency=settings.llm_max_concurrency,
            timeout_seconds=settings.llm_timeout_seconds,
        )
    if settings.llm_provider == "openai":
        key = settings.openai_api_key.get_secret_value()
        if not key:
            raise LLMError(
                "LLM_PROVIDER=openai but OPENAI_API_KEY is empty. "
                "Set it in .env or use LLM_PROVIDER=claude_cli (no API key needed)."
            )
        from app.llm.openai_provider import OpenAIProvider

        return OpenAIProvider(
            api_key=key,
            model=settings.resolved_openai_model,
            max_concurrency=settings.llm_max_concurrency,
            timeout_seconds=settings.llm_timeout_seconds,
        )
    raise LLMError(f"unknown LLM provider: {settings.llm_provider}")
