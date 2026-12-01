"""Batched summarization: chunking, truncation, ID mapping, cache granularity."""

from __future__ import annotations

import json
from datetime import UTC, datetime

from sqlalchemy import func, select

from app.clustering import cluster_articles
from app.database.engine import session_scope
from app.database.models import LLMCacheEntry
from app.domain.enums import ExtractionStatus
from app.domain.models import RetrievedArticle
from app.llm.base import LLMProvider, TokenUsage
from app.llm.claude_errors import ClaudeCLIError, ClaudeErrorCategory
from app.summarization.batch import (
    _validate_ids,
    chunk_by_size,
    summarize_articles_batched,
    synthesize_clusters_batched,
    truncate_for_batch,
)
from tests.conftest import make_claude_settings

NOW = datetime(2026, 7, 27, 8, 0, tzinfo=UTC)


def make_article(i: int, words: int = 150) -> RetrievedArticle:
    body = " ".join(f"word{n}" for n in range(words))
    return RetrievedArticle(
        source_name=f"src{i % 3}",
        headline=f"Distinct headline number {i}",
        url=f"https://example.test/a{i}",
        canonical_url=f"https://example.test/a{i}",
        body_text=body,
        word_count=words,
        content_hash=f"hash-{i:04d}",
        published_at=NOW,
        extraction_status=ExtractionStatus.EXTRACTED,
    )


class ScriptedBatchProvider(LLMProvider):
    """Answers batch prompts by echoing the requested IDs (like the fake CLI,
    but in-process for fast unit tests). Can fail the Nth call."""

    name = "scripted"
    model = "scripted-model"
    supports_batching = True

    def __init__(self, fail_on_call: int | None = None, fail_error: Exception | None = None):
        super().__init__()
        self.call_count = 0
        self.batch_sizes: list[int] = []
        self.models_used: list[str | None] = []
        self.prompts: list[str] = []
        self.fail_on_call = fail_on_call
        self.fail_error = fail_error or RuntimeError("scripted failure")

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        import re

        self.call_count += 1
        self.models_used.append(model)
        self.prompts.append(prompt)
        if self.fail_on_call is not None and self.call_count == self.fail_on_call:
            raise self.fail_error
        if "ARTICLE_ID" in prompt:
            ids = list(dict.fromkeys(re.findall(r"ARTICLE_ID: (\w+)", prompt)))
            self.batch_sizes.append(len(ids))
            items = [{"article_id": i, "one_sentence_summary": f"Summary {i}."} for i in ids]
            return json.dumps({"summaries": items}), TokenUsage(10, 5)
        ids = list(dict.fromkeys(re.findall(r"CLUSTER_ID: (\w+)", prompt)))
        self.batch_sizes.append(len(ids))
        items = [
            {
                "cluster_id": i,
                "neutral_headline": f"Headline {i}",
                "what_happened": "Something happened.",
                "why_it_matters": "It matters.",
            }
            for i in ids
        ]
        return json.dumps({"syntheses": items}), TokenUsage(10, 5)


class TestPureHelpers:
    def test_truncation_preserves_head_and_tail(self):
        body = " ".join(f"w{i}" for i in range(1000))
        truncated, was_truncated = truncate_for_batch(body, 100)
        assert was_truncated
        assert "w0" in truncated and "w999" in truncated
        assert "omitted for length" in truncated
        assert len(truncated.split()) <= 110

    def test_no_truncation_when_small(self):
        text, was_truncated = truncate_for_batch("short text", 100)
        assert text == "short text"
        assert not was_truncated

    def test_truncation_deterministic(self):
        body = " ".join(f"w{i}" for i in range(500))
        assert truncate_for_batch(body, 100) == truncate_for_batch(body, 100)

    def test_chunk_by_count(self):
        items = list(range(25))
        chunks = chunk_by_size(items, max_count=10, max_words=10_000, word_counter=lambda _: 1)
        assert [len(c) for c in chunks] == [10, 10, 5]

    def test_chunk_by_word_budget(self):
        items = [500] * 5
        chunks = chunk_by_size(items, max_count=10, max_words=1000, word_counter=lambda w: w)
        assert [len(c) for c in chunks] == [2, 2, 1]

    def test_validate_ids(self):
        assert _validate_ids(["A1", "A2"], ["A1", "A2"]) == ""
        assert "missing" in _validate_ids(["A1"], ["A1", "A2"])
        assert "duplicate" in _validate_ids(["A1", "A1", "A2"], ["A1", "A2"])
        assert "unknown" in _validate_ids(["A1", "A9"], ["A1"])


class TestBatchedSummaries:
    async def test_batch_sizes_respected(self, app_settings):
        articles = [make_article(i) for i in range(25)]
        provider = ScriptedBatchProvider()
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            results, outcome = await summarize_articles_batched(
                articles, provider, session, settings
            )
        assert len(results) == 25
        assert outcome.completed == 25
        assert provider.batch_sizes == [10, 10, 5]

    async def test_word_budget_respected(self, app_settings):
        articles = [make_article(i, words=400) for i in range(10)]
        provider = ScriptedBatchProvider()
        settings = make_claude_settings(
            "claude", claude_articles_per_batch=10, claude_max_input_words_per_batch=1000
        )
        with session_scope() as session:
            await summarize_articles_batched(articles, provider, session, settings)
        assert all(size <= 3 for size in provider.batch_sizes)

    async def test_cached_articles_never_sent(self, app_settings):
        articles = [make_article(i) for i in range(8)]
        settings = make_claude_settings("claude")
        provider1 = ScriptedBatchProvider()
        with session_scope() as session:
            await summarize_articles_batched(articles, provider1, session, settings)
        provider2 = ScriptedBatchProvider()
        with session_scope() as session:
            results, outcome = await summarize_articles_batched(
                articles, provider2, session, settings
            )
        assert len(results) == 8
        assert outcome.from_cache == 8
        assert provider2.call_count == 0  # zero LLM calls on unchanged rerun
        assert provider2.tracker.cache_hits == 8

    async def test_cache_granularity_survives_batch_boundary_changes(self, app_settings):
        """Changing batch size must not invalidate existing summaries."""
        articles = [make_article(i) for i in range(10)]
        with session_scope() as session:
            await summarize_articles_batched(
                articles,
                ScriptedBatchProvider(),
                session,
                make_claude_settings("claude", claude_articles_per_batch=10),
            )
        provider2 = ScriptedBatchProvider()
        with session_scope() as session:
            _, outcome = await summarize_articles_batched(
                articles,
                provider2,
                session,
                make_claude_settings("claude", claude_articles_per_batch=3),
            )
        assert outcome.from_cache == 10
        assert provider2.call_count == 0

    async def test_partial_failure_retries_only_that_batch(self, app_settings):
        articles = [make_article(i) for i in range(20)]
        # Call 2 (second chunk, first attempt) fails; its retry succeeds.
        provider = ScriptedBatchProvider(fail_on_call=2)
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            results, _outcome = await summarize_articles_batched(
                articles, provider, session, settings
            )
        assert len(results) == 20
        # Only the failed chunk was retried: chunk1 (1 call) + chunk2 failed
        # attempt + chunk2 retry. Chunk 1 was never re-sent.
        assert provider.call_count == 3
        assert provider.batch_sizes == [10, 10]  # successful parses only

    async def test_provider_unavailable_returns_partial(self, app_settings):
        articles = [make_article(i) for i in range(20)]
        limit_error = ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED, "usage limit reached"
        )
        provider = ScriptedBatchProvider(fail_on_call=2, fail_error=limit_error)
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            results, outcome = await summarize_articles_batched(
                articles, provider, session, settings
            )
        assert len(results) == 10  # first chunk completed and kept
        assert outcome.unavailable_reason
        assert provider.call_count == 2  # no retry, no further chunks

    async def test_batch_progress_persists_for_resume(self, app_settings):
        """Completed chunks are durable: an interrupted run resumes with only
        the remaining articles."""
        articles = [make_article(i) for i in range(20)]
        limit_error = ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED, "usage limit reached"
        )
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            await summarize_articles_batched(
                articles,
                ScriptedBatchProvider(fail_on_call=2, fail_error=limit_error),
                session,
                settings,
            )
        provider2 = ScriptedBatchProvider()
        with session_scope() as session:
            results, outcome = await summarize_articles_batched(
                articles, provider2, session, settings
            )
        assert len(results) == 20
        assert outcome.from_cache == 10  # first chunk was not repeated
        assert provider2.batch_sizes == [10]

    async def test_no_duplicate_summaries_in_cache(self, app_settings):
        articles = [make_article(i) for i in range(5)]
        settings = make_claude_settings("claude")
        with session_scope() as session:
            await summarize_articles_batched(articles, ScriptedBatchProvider(), session, settings)
            await summarize_articles_batched(articles, ScriptedBatchProvider(), session, settings)
            count = session.scalar(
                select(func.count(LLMCacheEntry.cache_key)).where(
                    LLMCacheEntry.task_type == "article_summary"
                )
            )
        assert count == 5


class TestBatchedSyntheses:
    async def test_clusters_batched_and_cached(self, app_settings):
        from tests.unit.test_clustering import load_fixture_articles

        articles = load_fixture_articles()
        clusters = cluster_articles(articles)
        settings = make_claude_settings("claude", claude_clusters_per_batch=6)
        provider = ScriptedBatchProvider()
        with session_scope() as session:
            summaries, _ = await summarize_articles_batched(articles, provider, session, settings)
            syntheses, _outcome = await synthesize_clusters_batched(
                clusters, summaries, provider, session, settings
            )
        assert len(syntheses) == len(clusters)
        # Publications guardrail: only real cluster members.
        for idx, synthesis in syntheses.items():
            assert set(synthesis.publications_covering) <= clusters[idx].sources

        provider2 = ScriptedBatchProvider()
        with session_scope() as session:
            syntheses2, outcome2 = await synthesize_clusters_batched(
                clusters, summaries, provider2, session, settings
            )
        assert len(syntheses2) == len(clusters)
        assert outcome2.from_cache == len(clusters)
        assert provider2.call_count == 0

    async def test_synthesis_prompt_carries_event_dates(self, app_settings):
        # Review #7: a January conviction ran as Monday's news — the
        # synthesis input must date events, not just publications.
        from tests.unit.test_clustering import load_fixture_articles

        articles = load_fixture_articles()
        clusters = cluster_articles(articles)
        settings = make_claude_settings("claude", claude_clusters_per_batch=6)
        provider = ScriptedBatchProvider()
        with session_scope() as session:
            summaries, _ = await summarize_articles_batched(articles, provider, session, settings)
            await synthesize_clusters_batched(clusters, summaries, provider, session, settings)
        synthesis_prompts = [p for p in provider.prompts if "CLUSTER_ID" in p]
        assert synthesis_prompts
        assert all("Event date: " in p for p in synthesis_prompts)


class AlwaysFailingProvider(ScriptedBatchProvider):
    """Every invocation raises — the 2026-08-10 outage shape (zero successful
    calls). Cycles through the supplied errors, repeating the last one."""

    def __init__(self, *errors: Exception):
        super().__init__()
        self._errors = list(errors)

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        self.call_count += 1
        raise self._errors[min(self.call_count - 1, len(self._errors) - 1)]


class TestBatchFailureDiagnostics:
    """A total LLM outage must name itself.

    On 2026-08-10 every Claude call failed and the only durable record was the
    bare phrase "LLM failure": the classifier had produced a category and a
    redacted message, and both were dropped before anything was persisted. The
    morning could not be diagnosed afterwards from the artifacts at all.
    """

    async def test_classified_failure_is_named(self, app_settings):
        articles = [make_article(i) for i in range(4)]
        provider = AlwaysFailingProvider(
            ClaudeCLIError(ClaudeErrorCategory.CLAUDE_PROCESS_FAILED, "claude exited with code 1")
        )
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            results, outcome = await summarize_articles_batched(
                articles, provider, session, settings
            )
        assert len(results) == 0
        assert outcome.failed_batches == 2  # one chunk, both attempts
        # A process failure is retryable, so the provider is NOT "gone" — this
        # is exactly the bucket that used to reach the report unnamed.
        assert not outcome.unavailable_reason
        assert "CLAUDE_PROCESS_FAILED" in outcome.failure_reason
        assert "claude exited with code 1" in outcome.failure_reason

    async def test_unavailable_provider_reported_once_on_its_own_channel(self, app_settings):
        articles = [make_article(i) for i in range(4)]
        provider = AlwaysFailingProvider(
            ClaudeCLIError(
                ClaudeErrorCategory.CLAUDE_AUTH_REQUIRED, "Claude Code is not authenticated"
            )
        )
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            _results, outcome = await summarize_articles_batched(
                articles, provider, session, settings
            )
        # The pre-existing, distinct path still owns this case; the new field
        # must not duplicate it (the pipeline prefers unavailable_reason).
        assert outcome.unavailable_reason
        assert not outcome.failure_reason

    async def test_unclassified_exception_keeps_its_type_but_not_its_text(self, app_settings):
        """Arbitrary exception text can carry prompt or article fragments and
        is never safe to persist — only classified, pre-redacted messages are.
        The TYPE still survives the retry wrapper, which beats "LLMError"."""
        articles = [make_article(i) for i in range(4)]
        provider = AlwaysFailingProvider(RuntimeError("prompt fragment: CONFIDENTIAL body text"))
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            _results, outcome = await summarize_articles_batched(
                articles, provider, session, settings
            )
        assert "RuntimeError" in outcome.failure_reason
        assert "CONFIDENTIAL" not in outcome.failure_reason
        assert "body text" not in outcome.failure_reason

    async def test_first_failure_wins(self, app_settings):
        """The failure that started the outage explains it better than the
        identical retries and later chunks that follow it."""
        articles = [make_article(i) for i in range(20)]
        empty = ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_INVALID_OUTPUT, "claude produced empty output"
        )
        timeout = ClaudeCLIError(
            ClaudeErrorCategory.CLAUDE_TIMEOUT, "invocation exceeded the timeout"
        )
        # The provider layer retries 3x INSIDE each chunk attempt, so the first
        # chunk attempt consumes calls 1-3; everything later times out.
        provider = AlwaysFailingProvider(empty, empty, empty, timeout)
        settings = make_claude_settings("claude", claude_articles_per_batch=10)
        with session_scope() as session:
            _results, outcome = await summarize_articles_batched(
                articles, provider, session, settings
            )
        # 2 chunks x 2 chunk-attempts x 3 provider retries.
        assert provider.call_count == 12
        assert outcome.failed_batches == 4  # chunk attempts, not provider retries
        assert "CLAUDE_INVALID_OUTPUT" in outcome.failure_reason
        assert "CLAUDE_TIMEOUT" not in outcome.failure_reason
