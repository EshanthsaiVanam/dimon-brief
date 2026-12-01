"""Anthropic provider. API key comes from Settings (SecretStr) and is passed
directly to the SDK client — never logged, never echoed."""

from __future__ import annotations

from app.llm.base import LLMProvider, TokenUsage


class AnthropicProvider(LLMProvider):
    name = "anthropic"

    def __init__(
        self,
        api_key: str,
        model: str,
        max_concurrency: int = 4,
        timeout_seconds: float = 120.0,
    ) -> None:
        super().__init__(max_concurrency=max_concurrency, timeout_seconds=timeout_seconds)
        from anthropic import AsyncAnthropic

        self.model = model
        self._client = AsyncAnthropic(api_key=api_key, timeout=timeout_seconds)

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        response = await self._client.messages.create(
            model=model or self.model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
        text = "".join(block.text for block in response.content if block.type == "text")
        usage = TokenUsage(
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )
        return text, usage
