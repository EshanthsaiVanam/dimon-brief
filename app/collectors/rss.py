"""Public-RSS collector — the default, credential-free ingestion path.

Each publication is read from its own public RSS feeds only: headline, link,
timestamp, section, and the feed's abstract. No article page is ever
requested, so there is nothing to sign in to and no paywall to meet. The
abstract stands in for the article body, which makes this a light,
demo-grade brief: every downstream stage (clustering, ranking, synthesis,
review, validation, source-health gates) runs unchanged, on far less text.

Articles from this collector carry ``extraction_notes == RSS_ABSTRACT_NOTE``
so later stages can tell abstract-only text from full text and scale their
expectations instead of failing.
"""

from __future__ import annotations

from app.collectors.base import BaseCollector, Fetcher, HttpxFetcher
from app.collectors.financial_times import FinancialTimesCollector
from app.collectors.ny_post import NYPostCollector
from app.collectors.ny_times import NYTimesCollector
from app.collectors.washington_post import WashingtonPostCollector
from app.collectors.wsj import WSJCollector
from app.domain.enums import AuthStatus, ExtractionStatus
from app.domain.models import ArticleCandidate, RetrievedArticle
from app.normalization import content_hash, word_count

RSS_ABSTRACT_NOTE = "rss abstract"

# Publications covered in RSS mode, in collection order. The feed lists live
# on the per-publisher adapters so both modes share one source of truth.
RSS_PUBLISHERS: tuple[type[BaseCollector], ...] = (
    WSJCollector,
    NYTimesCollector,
    WashingtonPostCollector,
    FinancialTimesCollector,
    NYPostCollector,
)


def is_abstract_only(article: RetrievedArticle) -> bool:
    """True when the article's text is a feed abstract, not the full story."""
    return article.extraction_notes == RSS_ABSTRACT_NOTE


class RssCollector(BaseCollector):
    """Feed-only view of one publication. Same ``source_name`` as the
    publication's full-text adapter, so citations, source health, and the
    dashboard treat both modes identically."""

    verification_label = "PUBLIC_RSS"
    requires_auth_for_articles = False
    homepage_url = ""

    def __init__(
        self,
        publisher: type[BaseCollector],
        fetcher: Fetcher | None = None,
        per_request_delay: float = 1.0,
        triage=None,
    ) -> None:
        super().__init__(
            fetcher=fetcher or HttpxFetcher(),
            article_fetcher=None,
            per_request_delay=per_request_delay,
            triage=triage,
        )
        self.source_name = publisher.source_name
        self.display_name = publisher.display_name
        # Instance attribute shadows the ClassVar on purpose: one class,
        # five feed sets.
        self.rss_feeds = list(publisher.rss_feeds)  # type: ignore[misc]
        self.opinion_url_hints = publisher.opinion_url_hints

    async def check_authentication(self) -> AuthStatus:
        # Public feeds only: there is no account involved.
        return AuthStatus.NOT_APPLICABLE

    async def retrieve_article(self, candidate: ArticleCandidate) -> RetrievedArticle:
        """Build the article record from feed metadata — no network request.

        A feed item with no description still yields a record (headline as
        text): a thin record is better than a silently missing story, and the
        summarizer is told the text is an abstract either way.
        """
        body = candidate.abstract.strip() or candidate.headline.strip()
        return RetrievedArticle(
            source_name=self.source_name,
            headline=candidate.headline,
            url=candidate.url,
            canonical_url=candidate.url,
            section=candidate.section,
            byline=candidate.byline,
            published_at=candidate.published_at,
            article_type=candidate.article_type,
            prominence_score=candidate.prominence_score,
            discovery_method=candidate.discovery_method,
            body_text=body,
            word_count=word_count(body),
            content_hash=content_hash(f"{candidate.headline}\n{body}"),
            extraction_status=ExtractionStatus.EXTRACTED if body else ExtractionStatus.FAILED,
            extraction_notes=RSS_ABSTRACT_NOTE,
        )


def make_rss_collectors(
    fetcher: Fetcher | None = None,
    per_request_delay: float = 1.0,
    triage_for=None,
) -> list[BaseCollector]:
    """One feed-only collector per publication.

    ``triage_for(display_name)`` optionally returns a triage callable for a
    publication (metadata-only LLM selection); ``None`` keeps feed order.
    """
    shared = fetcher or HttpxFetcher()
    return [
        RssCollector(
            publisher,
            fetcher=shared,
            per_request_delay=per_request_delay,
            triage=triage_for(publisher.display_name) if triage_for else None,
        )
        for publisher in RSS_PUBLISHERS
    ]
