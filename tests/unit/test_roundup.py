"""Roundup section: breadth for uncovered front/business stories, with
section-based screening so RSS shopping items can never qualify
(review #7: a talc settlement ranked 22/22 and vanished; supplement ads
carried prominence-based 'priority' flags)."""

from __future__ import annotations

from datetime import UTC, datetime

from app.briefing.roundup import ROUNDUP_HEADING, build_roundup
from app.clustering.cluster import ClusterDraft
from app.domain.enums import ArticleType
from app.domain.models import RankingSignals, RetrievedArticle

NOW = datetime(2026, 7, 29, 8, 0, tzinfo=UTC)


def _cluster(
    headline: str,
    source: str = "wsj",
    section: str = "Business & Finance",
    prominence: float = 0.6,
    article_type: ArticleType = ArticleType.REPORTING,
) -> ClusterDraft:
    url = f"https://{source}.example/{headline.lower().replace(' ', '-')[:40]}"
    return ClusterDraft(
        articles=[
            RetrievedArticle(
                source_name=source,
                headline=headline,
                url=url,
                canonical_url=url,
                section=section,
                body_text="Company results and market detail. " * 20,
                published_at=NOW,
                prominence_score=prominence,
                article_type=article_type,
            )
        ]
    )


def _ranked(clusters, signals=None):
    return [
        (c, (signals or {}).get(i, RankingSignals()), float(len(clusters) - i))
        for i, c in enumerate(clusters)
    ]


class TestBuildRoundup:
    def test_uncovered_business_story_included(self):
        ranked = _ranked(
            [
                _cluster("Covered Lead Story"),
                _cluster("J&J sets $5.5 billion deal on talc suits"),
            ]
        )
        markdown, urls = build_roundup(ranked, covered=[0])
        assert ROUNDUP_HEADING in markdown
        assert "**J&J sets $5.5 billion deal on talc suits**" in markdown
        assert "[Wall Street Journal](" in markdown
        assert len(urls) == 1

    def test_covered_clusters_excluded(self):
        ranked = _ranked([_cluster("Covered Story")])
        markdown, urls = build_roundup(ranked, covered=[0])
        assert markdown == "" and urls == set()

    def test_ny_post_us_news_qualifies(self):
        # The audit found NY Post front-page-worthy items live under the
        # us-news/world-news RSS feeds — without them the roundup would
        # silently become a WSJ/FT-only section.
        ranked = _ranked(
            [_cluster("Congress demands CXMT security probe", source="ny_post", section="us-news")]
        )
        markdown, _ = build_roundup(ranked, covered=[])
        assert "Congress demands CXMT security probe" in markdown
        assert "[New York Post](" in markdown

    def test_prominence_only_cluster_excluded(self):
        # A top-of-feed Style item has prominence 1.0 but no qualifying
        # section: placement is section-based, never prominence.
        ranked = _ranked(
            [_cluster("A charming lifestyle feature", section="Style", prominence=1.0)]
        )
        assert build_roundup(ranked, covered=[]) == ("", set())

    def test_shopping_headlines_screened(self):
        ranked = _ranked(
            [
                _cluster("This supplement is 20% off right now", section="business"),
                _cluster("We tested the best air fryer deals", section="business"),
                _cluster("Our honest review of a hair gadget", section="business"),
            ]
        )
        assert build_roundup(ranked, covered=[]) == ("", set())

    def test_opinion_and_off_topic_clusters_excluded(self):
        clusters = [
            _cluster("A sharp opinion on markets", article_type=ArticleType.OPINION),
            _cluster("Sports story in business section"),
        ]
        signals = {1: RankingSignals(off_topic_penalty=0.33)}
        assert build_roundup(_ranked(clusters, signals), covered=[]) == ("", set())

    def test_cap_and_rank_order(self):
        ranked = _ranked([_cluster(f"Distinct business story number {i}") for i in range(12)])
        markdown, urls = build_roundup(ranked, covered=[], limit=8)
        assert len(urls) == 8
        assert markdown.count("- **") == 8
        # Rank order preserved: story 0 first, story 7 last, story 8 absent.
        assert markdown.index("number 0") < markdown.index("number 7")
        assert "number 8" not in markdown

    def test_stub_headline_never_used(self):
        ranked = _ranked([_cluster("Factiva", section="Front Page")])
        assert build_roundup(ranked, covered=[]) == ("", set())
