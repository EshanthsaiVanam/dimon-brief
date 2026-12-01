"""Staged summarization: per-article structured summaries, then cross-source
cluster synthesis. Both stages cache by (content hash, task, model, prompt version)."""

from __future__ import annotations

import hashlib
import logging

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.clustering.cluster import ClusterDraft
from app.domain.models import ArticleSummaryModel, ClusterSynthesisModel, RetrievedArticle
from app.llm.base import LLMProvider
from app.llm.cache import cache_get, cache_put, make_cache_key
from app.summarization import prompts

logger = logging.getLogger(__name__)

MAX_BODY_CHARS = 12_000


def _body_with_note(article: RetrievedArticle) -> str:
    """Article text for the prompt, flagged when it is only a feed abstract."""
    from app.collectors.rss import is_abstract_only

    body = article.body_text[:MAX_BODY_CHARS]
    return f"{prompts.ABSTRACT_ONLY_NOTE}\n{body}" if is_abstract_only(article) else body


MAX_EXCERPT_CHARS = 1_200


class AdjudicationResult(BaseModel):
    same_event: bool
    relation: str = Field(default="separate")
    reason: str = ""


async def summarize_article(
    article: RetrievedArticle,
    provider: LLMProvider,
    session: Session | None = None,
) -> ArticleSummaryModel:
    """Stage 1+2: factual extraction and concise summary for one article."""
    key = make_cache_key(
        article.content_hash, "article_summary", provider.model, prompts.ARTICLE_SUMMARY_VERSION
    )
    if session is not None:
        cached = cache_get(session, key, ArticleSummaryModel)
        if cached is not None:
            provider.tracker.record_cache_hit()
            return cached

    prompt = prompts.ARTICLE_SUMMARY_PROMPT.format(
        publication=article.source_name,
        headline=article.headline,
        section=article.section or "unknown",
        article_type=article.article_type.value,
        published=article.published_at.isoformat() if article.published_at else "unknown",
        body=_body_with_note(article),
    )
    result = await provider.complete_structured(
        ArticleSummaryModel, prompts.ARTICLE_SUMMARY_SYSTEM, prompt, max_tokens=1500
    )
    if session is not None:
        cache_put(
            session,
            key,
            result,
            model=provider.model,
            task_type="article_summary",
            prompt_version=prompts.ARTICLE_SUMMARY_VERSION,
        )
    return result


async def synthesize_cluster(
    cluster: ClusterDraft,
    summaries: dict[str, ArticleSummaryModel],
    provider: LLMProvider,
    session: Session | None = None,
) -> ClusterSynthesisModel:
    """Stage 3+4: cross-source synthesis and framing comparison for one cluster."""
    publications = sorted(cluster.sources)
    combined = hashlib.sha256(
        "|".join(sorted(a.content_hash for a in cluster.articles)).encode()
    ).hexdigest()
    key = make_cache_key(
        combined, "cluster_synthesis", provider.model, prompts.CLUSTER_SYNTHESIS_VERSION
    )
    if session is not None:
        cached = cache_get(session, key, ClusterSynthesisModel)
        if cached is not None:
            provider.tracker.record_cache_hit()
            return cached

    summary_blocks: list[str] = []
    for art in cluster.articles:
        s = summaries.get(art.url)
        if s is None:
            continue
        facts = "; ".join(f.fact for f in s.key_facts[:6])
        summary_blocks.append(
            f"- [{art.source_name}] ({art.article_type.value}) {art.headline}\n"
            f"  Summary: {s.one_sentence_summary}\n"
            f"  Key facts: {facts}\n"
            f"  Why it matters: {s.why_it_matters}\n"
            f"  Uncertainties: {'; '.join(s.uncertainties) or 'none noted'}"
        )

    prompt = prompts.CLUSTER_SYNTHESIS_PROMPT.format(
        title=cluster.canonical_title,
        publications=", ".join(publications),
        summaries="\n".join(summary_blocks),
    )
    result = await provider.complete_structured(
        ClusterSynthesisModel, prompts.CLUSTER_SYNTHESIS_SYSTEM, prompt, max_tokens=1800
    )
    # Guardrail: the synthesis may never claim publications that are not in the cluster.
    result.publications_covering = [p for p in result.publications_covering if p in publications]
    if not result.publications_covering:
        result.publications_covering = publications
    if session is not None:
        cache_put(
            session,
            key,
            result,
            model=provider.model,
            task_type="cluster_synthesis",
            prompt_version=prompts.CLUSTER_SYNTHESIS_VERSION,
        )
    return result


async def adjudicate_pair(
    a: RetrievedArticle,
    b: RetrievedArticle,
    provider: LLMProvider,
) -> bool:
    """LLM adjudication for ambiguous cluster assignments only."""
    prompt = prompts.ADJUDICATION_PROMPT.format(
        source_a=a.source_name,
        headline_a=a.headline,
        excerpt_a=a.body_text[:MAX_EXCERPT_CHARS],
        source_b=b.source_name,
        headline_b=b.headline,
        excerpt_b=b.body_text[:MAX_EXCERPT_CHARS],
    )
    try:
        result = await provider.complete_structured(
            AdjudicationResult, prompts.ADJUDICATION_SYSTEM, prompt, max_tokens=300
        )
    except Exception:
        logger.warning("adjudication failed; keeping articles separate")
        return False
    return result.same_event
