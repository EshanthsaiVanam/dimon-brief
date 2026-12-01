"""Deterministic front-and-business roundup — breadth without bloat.

One line per top-ranked UNCOVERED cluster whose placement says front page or
business: real headline, display source, citation link. Zero LLM text, so it
can neither fabricate nor be stripped; it is appended after the editorial
review (same trust class as the stats frame) and before final citation
validation. Review #7: single-paper business stories (a $5.5B talc
settlement ranked 22/22) can never fit a 13-cluster narrative — this is
where they surface instead of vanishing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

from app.briefing.composer import display_source
from app.clustering.cluster import ClusterDraft
from app.domain.enums import ArticleType
from app.domain.models import RankingSignals, RetrievedArticle
from app.ranking.scorer import is_off_topic_article

ROUNDUP_HEADING = "## ALSO ON THE FRONT AND BUSINESS PAGES"

# Placement is SECTION-based, never prominence: every RSS feed's lead story
# carries prominence 1.0, which is how top-of-feed shopping items earned
# "priority" flags. Tokens cover the Factiva vocabulary (Front Page,
# Business & Finance, Markets, Economy, World) and exact labels cover its
# aliases plus NY Post's front-page-worthy RSS feeds (audited 2026-07-29 —
# without us-news/world-news the roundup would silently go WSJ/FT-only).
_SECTION_TOKENS = ("front", "business", "financ", "market", "econom")
_SECTION_EXACT = frozenset(
    {"page one", "a section", "a-section", "news", "world", "us-news", "world-news"}
)
# Shopping/affiliate phrasing that survives the off-topic token filter.
_SHOPPING_RE = re.compile(r"(?i)\d+\s*%\s*off|honest review|best \S+ deals?|we tested")


def _section_qualifies(section: str) -> bool:
    probe = " ".join(section.lower().split())
    return any(t in probe for t in _SECTION_TOKENS) or probe in _SECTION_EXACT


def _roundup_article(cluster: ClusterDraft) -> RetrievedArticle | None:
    """The cluster's best front/business-placed, screened, reported article."""
    for art in sorted(cluster.articles, key=lambda a: -a.prominence_score):
        if art.article_type in (ArticleType.OPINION, ArticleType.EDITORIAL):
            continue
        if not _section_qualifies(art.section or ""):
            continue
        if len(art.headline.split()) < 3:
            continue  # page furniture never headlines a roundup line
        if _SHOPPING_RE.search(art.headline):
            continue
        if is_off_topic_article(art.headline, art.body_text or ""):
            continue
        return art
    return None


def build_roundup(
    ranked: Sequence[tuple[ClusterDraft, RankingSignals, float]],
    covered: Sequence[int],
    limit: int = 8,
) -> tuple[str, set[str]]:
    """(markdown section, cited URLs) — or ("", set()) when nothing
    qualifies. Items follow rank order; one line per cluster."""
    covered_set = set(covered)
    lines: list[str] = []
    urls: set[str] = set()
    for i, (cluster, signals, _score) in enumerate(ranked):
        if len(lines) >= limit:
            break
        if i in covered_set:
            continue
        if signals.off_topic_penalty > 0 or signals.opinion_penalty > 0:
            continue
        art = _roundup_article(cluster)
        if art is None:
            continue
        url = art.canonical_url or art.url
        if url in urls:
            continue
        urls.add(url)
        lines.append(f"- **{art.headline.strip()}** — [{display_source(art.source_name)}]({url})")
    if not lines:
        return "", set()
    return f"{ROUNDUP_HEADING}\n\n" + "\n".join(lines) + "\n", urls
