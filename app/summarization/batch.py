"""Batched summarization and cluster synthesis.

One Claude invocation handles many items, but caching stays ITEM-level: cache
keys are per article-content-hash / per cluster-member-hash and are unaffected
by batch boundaries, so changing batch sizes never invalidates summaries and a
rerun of unchanged data makes zero LLM calls.

Failure isolation: each chunk is validated (schema + exact ID mapping) and
committed to the cache independently; a failed chunk gets ONE narrow retry and
never disturbs other chunks. If the provider becomes unavailable (usage limit,
auth expiry), partial results are returned together with the classified error
so the pipeline can continue in degraded mode.
"""

from __future__ import annotations

import hashlib
import logging

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.clustering.cluster import ClusterDraft
from app.config import Settings
from app.domain.models import ArticleSummaryModel, ClusterSynthesisModel, RetrievedArticle
from app.llm.base import LLMProvider, safe_error_label
from app.llm.cache import cache_get, cache_put, make_cache_key
from app.summarization import prompts

logger = logging.getLogger(__name__)

TRUNCATION_HEAD_RATIO = 0.7


class BatchSummaryItem(ArticleSummaryModel):
    article_id: str


class BatchArticleSummaries(BaseModel):
    summaries: list[BatchSummaryItem] = Field(default_factory=list)


class BatchSynthesisItem(ClusterSynthesisModel):
    cluster_id: str


class BatchClusterSyntheses(BaseModel):
    syntheses: list[BatchSynthesisItem] = Field(default_factory=list)


class BatchOutcome(BaseModel):
    """Partial-tolerant result of a batched stage."""

    model_config = {"arbitrary_types_allowed": True}

    completed: int = 0
    from_cache: int = 0
    failed_batches: int = 0
    unavailable_reason: str = ""  # non-empty => provider became unavailable
    # Why the first chunk failed, when the provider did NOT declare itself
    # unavailable. Without it a total LLM outage reaches the run report as the
    # bare words "LLM failure" and cannot be told apart afterwards from an
    # auth lapse, an empty response, or a crashed subprocess (2026-08-10).
    failure_reason: str = ""


def route_and_date(article: RetrievedArticle) -> str:
    """'print edition, published 2026-07-28' — the session-dating label that
    travels with every article line (and into the review's records)."""
    published = (
        article.published_at.strftime("%Y-%m-%d") if article.published_at else "date unknown"
    )
    route = "print edition" if article.discovery_method == "factiva" else "live/web"
    return f"{route}, published {published}"


def truncate_for_batch(body: str, max_words: int) -> tuple[str, bool]:
    """Deterministic truncation preserving the lead and the conclusion.

    Keeps the head (lead + key paragraphs) and the tail (conclusion), drops
    the middle, and marks the cut explicitly so the model cannot silently
    claim coverage of omitted sections.
    """
    words = body.split()
    if len(words) <= max_words:
        return body, False
    head_count = max(1, int(max_words * TRUNCATION_HEAD_RATIO))
    tail_count = max(1, max_words - head_count)
    head = " ".join(words[:head_count])
    tail = " ".join(words[-tail_count:])
    return f"{head}\n\n[... middle of article omitted for length ...]\n\n{tail}", True


def chunk_by_size[T](items: list[T], max_count: int, max_words: int, word_counter) -> list[list[T]]:
    """Greedy chunking bounded by item count and total word budget."""
    chunks: list[list[T]] = []
    current: list[T] = []
    current_words = 0
    for item in items:
        item_words = word_counter(item)
        if current and (len(current) >= max_count or current_words + item_words > max_words):
            chunks.append(current)
            current = []
            current_words = 0
        current.append(item)
        current_words += item_words
    if current:
        chunks.append(current)
    return chunks


def _validate_ids(returned: list[str], expected: list[str]) -> str:
    """Return an error description, or '' when the ID mapping is exact."""
    expected_set = set(expected)
    returned_set = set(returned)
    problems = []
    if len(returned) != len(returned_set):
        dupes = sorted({i for i in returned if returned.count(i) > 1})
        problems.append(f"duplicate ids: {', '.join(dupes)}")
    if missing := sorted(expected_set - returned_set):
        problems.append(f"missing ids: {', '.join(missing)}")
    if unknown := sorted(returned_set - expected_set):
        problems.append(f"unknown ids: {', '.join(unknown)}")
    return "; ".join(problems)


def _provider_unavailable(exc: Exception) -> bool:
    return getattr(exc, "provider_unavailable", False) is True


def _text_note(article: RetrievedArticle, truncated: bool) -> str:
    """What kind of text the summarizer is looking at, when it is not a
    whole article: a truncated one, or (RSS mode) only the feed abstract."""
    from app.collectors.rss import is_abstract_only

    if is_abstract_only(article):
        return f"\n{prompts.ABSTRACT_ONLY_NOTE}"
    if truncated:
        return "\nCONTENT TRUNCATED: the middle of this article was omitted for length."
    return ""


def _per_article_word_cap(settings: Settings) -> int:
    return max(
        500, settings.claude_max_input_words_per_batch // max(1, settings.claude_articles_per_batch)
    )


async def summarize_articles_batched(
    articles: list[RetrievedArticle],
    provider: LLMProvider,
    session: Session,
    settings: Settings,
) -> tuple[dict[str, ArticleSummaryModel], BatchOutcome]:
    """Summarize articles in batches. Returns (url -> summary, outcome)."""
    outcome = BatchOutcome()
    results: dict[str, ArticleSummaryModel] = {}
    # Per-task model routing folds into the cache key, so switching a stage
    # between sonnet and opus regenerates only that stage.
    model = provider.model_for("article_summary")

    # 1. Item-level cache first — cached articles never reach Claude.
    uncached: list[RetrievedArticle] = []
    for article in articles:
        key = make_cache_key(
            article.content_hash,
            "article_summary",
            model,
            prompts.BATCH_ARTICLE_SUMMARY_VERSION,
        )
        cached = cache_get(session, key, ArticleSummaryModel)
        if cached is not None:
            results[article.url] = cached
            provider.tracker.record_cache_hit()
            outcome.from_cache += 1
        else:
            uncached.append(article)

    word_cap = _per_article_word_cap(settings)
    chunks = chunk_by_size(
        uncached,
        settings.claude_articles_per_batch,
        settings.claude_max_input_words_per_batch,
        lambda a: min(a.word_count or len(a.body_text.split()), word_cap),
    )

    for chunk in chunks:
        ids = [f"A{i + 1}" for i in range(len(chunk))]
        by_id = dict(zip(ids, chunk, strict=True))
        blocks = []
        for article_id, article in by_id.items():
            body, truncated = truncate_for_batch(article.body_text, word_cap)
            blocks.append(
                prompts.BATCH_ARTICLE_BLOCK.format(
                    article_id=article_id,
                    publication=article.source_name,
                    headline=article.headline,
                    section=article.section or "unknown",
                    article_type=article.article_type.value,
                    published=article.published_at.isoformat()
                    if article.published_at
                    else "unknown",
                    truncation_note=_text_note(article, truncated),
                    body=body,
                )
            )
        prompt = prompts.BATCH_ARTICLE_SUMMARY_PROMPT.format(
            count=len(chunk), articles="\n\n".join(blocks), ids=", ".join(ids)
        )

        parsed = await run_chunk_with_id_retry(
            provider,
            BatchArticleSummaries,
            prompts.BATCH_ARTICLE_SUMMARY_SYSTEM,
            prompt,
            expected_ids=ids,
            id_getter=lambda batch: [s.article_id for s in batch.summaries],
            max_tokens=min(8000, 1200 * len(chunk)),
            outcome=outcome,
            model=model,
        )
        if parsed is None:
            if outcome.unavailable_reason:
                break  # provider gone — stop sending chunks, keep partials
            continue  # this chunk failed; others proceed

        for item in parsed.summaries:
            article = by_id[item.article_id]
            summary = ArticleSummaryModel(**item.model_dump(exclude={"article_id"}))
            results[article.url] = summary
            cache_put(
                session,
                make_cache_key(
                    article.content_hash,
                    "article_summary",
                    model,
                    prompts.BATCH_ARTICLE_SUMMARY_VERSION,
                ),
                summary,
                model=model,
                task_type="article_summary",
                prompt_version=prompts.BATCH_ARTICLE_SUMMARY_VERSION,
            )
            outcome.completed += 1
        # Batch-level checkpoint: an interrupt after this point never repeats
        # this chunk — its results are already in the durable cache.
        session.commit()

    return results, outcome


def cluster_cache_key(cluster: ClusterDraft, provider: LLMProvider) -> str:
    combined = hashlib.sha256(
        "|".join(sorted(a.content_hash for a in cluster.articles)).encode()
    ).hexdigest()
    return make_cache_key(
        combined,
        "cluster_synthesis",
        provider.model_for("cluster_synthesis"),
        prompts.BATCH_CLUSTER_SYNTHESIS_VERSION,
    )


async def synthesize_clusters_batched(
    clusters: list[ClusterDraft],
    summaries: dict[str, ArticleSummaryModel],
    provider: LLMProvider,
    session: Session,
    settings: Settings,
) -> tuple[dict[int, ClusterSynthesisModel], BatchOutcome]:
    """Synthesize clusters in batches. Returns (cluster index -> synthesis)."""
    outcome = BatchOutcome()
    results: dict[int, ClusterSynthesisModel] = {}

    uncached: list[tuple[int, ClusterDraft]] = []
    for idx, cluster in enumerate(clusters):
        cached = cache_get(session, cluster_cache_key(cluster, provider), ClusterSynthesisModel)
        if cached is not None:
            results[idx] = cached
            provider.tracker.record_cache_hit()
            outcome.from_cache += 1
        else:
            uncached.append((idx, cluster))

    def cluster_words(entry: tuple[int, ClusterDraft]) -> int:
        _, cluster = entry
        return sum(
            len(summaries[a.url].one_sentence_summary.split()) + 80
            for a in cluster.articles
            if a.url in summaries
        )

    chunks = chunk_by_size(
        uncached,
        settings.claude_clusters_per_batch,
        settings.claude_max_input_words_per_batch,
        cluster_words,
    )

    for chunk in chunks:
        ids = [f"C{i + 1}" for i in range(len(chunk))]
        by_id = dict(zip(ids, chunk, strict=True))
        blocks = []
        for cluster_id, (_, cluster) in by_id.items():
            summary_lines = []
            for art in cluster.articles:
                s = summaries.get(art.url)
                if s is None:
                    continue
                facts = "; ".join(f.fact for f in s.key_facts[:6])
                # The publication date (and print-vs-live route) travels with
                # every summary: without it, Monday's closing figures and
                # Tuesday's intraday figures read as one session. The event
                # date travels too (review #7: a January conviction ran as
                # Monday's news).
                summary_lines.append(
                    f"- [{art.source_name}] ({art.article_type.value}; "
                    f"{route_and_date(art)}) {art.headline}\n"
                    f"  Event date: {s.event_date or 'not stated'}\n"
                    f"  Summary: {s.one_sentence_summary}\n"
                    f"  Key facts: {facts}\n"
                    f"  Why it matters: {s.why_it_matters}\n"
                    f"  Uncertainties: {'; '.join(s.uncertainties) or 'none noted'}"
                )
            blocks.append(
                prompts.BATCH_CLUSTER_BLOCK.format(
                    cluster_id=cluster_id,
                    title=cluster.canonical_title,
                    publications=", ".join(sorted(cluster.sources)),
                    summaries="\n".join(summary_lines) or "(no summaries available)",
                )
            )
        prompt = prompts.BATCH_CLUSTER_SYNTHESIS_PROMPT.format(
            count=len(chunk), clusters="\n\n".join(blocks), ids=", ".join(ids)
        )

        parsed = await run_chunk_with_id_retry(
            provider,
            BatchClusterSyntheses,
            prompts.BATCH_CLUSTER_SYNTHESIS_SYSTEM,
            prompt,
            expected_ids=ids,
            id_getter=lambda batch: [s.cluster_id for s in batch.syntheses],
            max_tokens=min(8000, 1500 * len(chunk)),
            outcome=outcome,
            model=provider.model_for("cluster_synthesis"),
        )
        if parsed is None:
            if outcome.unavailable_reason:
                break
            continue

        for item in parsed.syntheses:
            idx, cluster = by_id[item.cluster_id]
            synthesis = ClusterSynthesisModel(**item.model_dump(exclude={"cluster_id"}))
            # Guardrail: never a publication whose article is not in the cluster.
            allowed = sorted(cluster.sources)
            synthesis.publications_covering = [
                p for p in synthesis.publications_covering if p in allowed
            ] or allowed
            results[idx] = synthesis
            cache_put(
                session,
                cluster_cache_key(cluster, provider),
                synthesis,
                model=provider.model_for("cluster_synthesis"),
                task_type="cluster_synthesis",
                prompt_version=prompts.BATCH_CLUSTER_SYNTHESIS_VERSION,
            )
            outcome.completed += 1
        session.commit()

    return results, outcome


async def run_chunk_with_id_retry[B: BaseModel](
    provider: LLMProvider,
    schema: type[B],
    system: str,
    prompt: str,
    *,
    expected_ids: list[str],
    id_getter,
    max_tokens: int,
    outcome: BatchOutcome,
    model: str | None = None,
) -> B | None:
    """One chunk call + one narrow ID-correction retry. Returns None on failure
    (recording it); sets outcome.unavailable_reason when the provider is gone."""
    attempt_prompt = prompt
    for attempt in (1, 2):
        try:
            parsed = await provider.complete_structured(
                schema, system, attempt_prompt, max_tokens=max_tokens, model=model
            )
        except Exception as exc:
            outcome.failed_batches += 1
            provider.tracker.record_failed_batch()
            label = safe_error_label(exc)
            if _provider_unavailable(exc):
                outcome.unavailable_reason = getattr(exc, "safe_message", "") or str(
                    getattr(exc, "category", "provider unavailable")
                )
                logger.warning("llm provider unavailable during batch: %s", label)
                return None
            # First failure wins: the one that started the outage explains it
            # better than the identical retries that follow.
            if not outcome.failure_reason:
                outcome.failure_reason = label
            logger.warning("batch chunk failed (attempt %d): %s", attempt, label)
            if attempt == 2:
                return None
            continue

        id_error = _validate_ids(id_getter(parsed), expected_ids)
        if not id_error:
            return parsed
        logger.warning("batch id mapping invalid (attempt %d): %s", attempt, id_error)
        if attempt == 2:
            outcome.failed_batches += 1
            provider.tracker.record_failed_batch()
            if not outcome.failure_reason:
                # Built from our own ids, so it carries no model or article text.
                outcome.failure_reason = f"invalid id mapping: {id_error}"[:300]
            return None
        attempt_prompt = (
            f"{prompt}\n\nYour previous response had an ID problem: {id_error}. "
            f"Return the corrected full response covering exactly these ids: "
            f"{', '.join(expected_ids)}."
        )
    return None
