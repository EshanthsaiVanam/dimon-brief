import pytest
from pydantic import BaseModel

from app.domain.models import ArticleSummaryModel
from app.llm.base import (
    LLMError,
    LLMProvider,
    PayloadRejectedError,
    TokenUsage,
    extract_json_block,
)
from app.llm.mock import MockProvider


class TinySchema(BaseModel):
    answer: str
    score: float = 0.5


class FlakyProvider(LLMProvider):
    """Returns malformed output N times, then valid output."""

    name = "flaky"
    model = "flaky-model"

    def __init__(self, bad_responses: int) -> None:
        super().__init__()
        self.bad_remaining = bad_responses
        self.calls = 0

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        self.calls += 1
        if self.bad_remaining > 0:
            self.bad_remaining -= 1
            return "this is not json at all", TokenUsage(10, 5)
        return '{"answer": "ok", "score": 0.9}', TokenUsage(10, 5)


class TestExtractJsonBlock:
    def test_plain_object(self):
        assert extract_json_block('{"a": 1}') == '{"a": 1}'

    def test_fenced_object(self):
        assert extract_json_block('```json\n{"a": 1}\n```') == '{"a": 1}'

    def test_surrounding_prose(self):
        assert extract_json_block('Here you go: {"a": 1} hope that helps') == '{"a": 1}'

    def test_no_json_raises(self):
        with pytest.raises(ValueError):
            extract_json_block("no json here")


class TestStructuredCompletion:
    async def test_retries_malformed_then_succeeds(self):
        provider = FlakyProvider(bad_responses=2)
        result = await provider.complete_structured(TinySchema, "sys", "prompt", max_attempts=3)
        assert result.answer == "ok"
        assert provider.calls == 3

    async def test_fails_after_max_attempts(self):
        provider = FlakyProvider(bad_responses=10)
        with pytest.raises(LLMError):
            await provider.complete_structured(TinySchema, "sys", "prompt", max_attempts=2)

    async def test_rejects_secret_payload(self):
        provider = MockProvider()
        with pytest.raises(PayloadRejectedError):
            await provider.complete_structured(
                TinySchema, "sys", "the article said api_key=abc123def456 in passing"
            )
        with pytest.raises(PayloadRejectedError):
            await provider.complete_structured(
                TinySchema, "sys", "Cookie: session=abcdef123456; more text"
            )

    async def test_usage_tracked(self):
        provider = FlakyProvider(bad_responses=0)
        await provider.complete_structured(TinySchema, "sys", "prompt")
        summary = provider.tracker.summary()
        assert summary["llm_calls"] == 1
        assert summary["input_tokens"] == 10
        assert summary["output_tokens"] == 5


class TestMockProvider:
    async def test_produces_valid_article_summary(self):
        provider = MockProvider()
        result = await provider.complete_structured(
            ArticleSummaryModel,
            "You summarize articles.",
            "HEADLINE: Fed holds rates\n\nARTICLE TEXT:\nThe Federal Reserve held rates "
            "steady on Wednesday. Officials signaled patience on cuts.",
        )
        assert isinstance(result, ArticleSummaryModel)
        assert result.one_sentence_summary
        assert "Federal Reserve" in result.one_sentence_summary or result.entities


class TestMockEventDate:
    async def test_mock_never_fabricates_event_date(self):
        # The mock invents nothing: without a stated event date the summary
        # carries null, never a fabricated "Mock event date." string.
        provider = MockProvider()
        summary = await provider.complete_structured(
            ArticleSummaryModel,
            "You summarize articles.",
            "HEADLINE: A story\nARTICLE TEXT:\nSomething happened today.",
        )
        assert summary.event_date is None
