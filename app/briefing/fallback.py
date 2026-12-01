"""Deterministic fallback cluster synthesis for degraded-brief mode.

Built ONLY from validated cached article summaries — no LLM call, no invented
comparison or disagreement. Used when Claude becomes unavailable mid-run
(usage limit, expired auth) after summaries already exist.
"""

from __future__ import annotations

from app.clustering.cluster import ClusterDraft
from app.domain.models import ArticleSummaryModel, ClusterSynthesisModel


def build_fallback_synthesis(
    cluster: ClusterDraft,
    summaries: dict[str, ArticleSummaryModel],
) -> ClusterSynthesisModel | None:
    """Deterministic digest of a cluster. Returns None when no member article
    has a validated summary (nothing safe to publish)."""
    summarized = [a for a in cluster.articles if a.url in summaries]
    if not summarized:
        return None

    ordered = sorted(summarized, key=lambda a: -a.prominence_score)
    sentences: list[str] = []
    for article in ordered[:3]:
        sentence = summaries[article.url].one_sentence_summary.strip()
        if sentence and sentence not in sentences:
            sentences.append(sentence)

    why = next(
        (
            summaries[a.url].why_it_matters.strip()
            for a in ordered
            if summaries[a.url].why_it_matters.strip()
        ),
        "See the cited articles for context.",
    )
    uncertainties = "; ".join(
        dict.fromkeys(u for a in ordered for u in summaries[a.url].uncertainties if u.strip())
    )

    return ClusterSynthesisModel(
        neutral_headline=cluster.canonical_title,
        what_happened=" ".join(sentences),
        why_it_matters=why,
        whats_new="",
        publications_covering=sorted(cluster.sources),
        factual_agreement="",
        # Honesty: no framing comparison is manufactured without the LLM pass.
        emphasis_differences="",
        framing_differences="",
        unique_facts=[],
        reporting_vs_opinion="",
        uncertainties=uncertainties,
    )
