"""OpenAI provider. API key comes from Settings (SecretStr) and is passed
directly to the SDK client — never logged, never echoed."""

from __future__ import annotations

from app.llm.base import LLMProvider, TokenUsage


class OpenAIProvider(LLMProvider):
    name = "openai"

    def __init__(
        self,
        api_key: str,
        model: str,
        max_concurrency: int = 4,
        timeout_seconds: float = 120.0,
    ) -> None:
        super().__init__(max_concurrency=max_concurrency, timeout_seconds=timeout_seconds)
        from openai import AsyncOpenAI

        self.model = model
        self._client = AsyncOpenAI(api_key=api_key, timeout=timeout_seconds)

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        response = await self._client.chat.completions.create(
            model=model or self.model,
            max_tokens=max_tokens,
            response_format={"type": "json_object"},
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
        )
        text = response.choices[0].message.content or ""
        usage = TokenUsage(
            input_tokens=response.usage.prompt_tokens if response.usage else 0,
            output_tokens=response.usage.completion_tokens if response.usage else 0,
        )
        return text, usage
