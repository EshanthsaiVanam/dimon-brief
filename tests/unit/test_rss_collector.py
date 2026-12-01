"""RSS (default, credential-free) collector: feed metadata -> article records.

All feeds here are synthetic XML; no network is touched.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from app.collectors.base import FetchResult, feed_abstract
from app.collectors.ny_post import NYPostCollector
from app.collectors.rss import (
    RSS_ABSTRACT_NOTE,
    RSS_PUBLISHERS,
    RssCollector,
    is_abstract_only,
    make_rss_collectors,
)
from app.collectors.wsj import WSJCollector
from app.domain.enums import AuthStatus, ExtractionStatus
from app.domain.models import ArticleCandidate


def _rss(items: list[tuple[str, str, str]]) -> str:
    """(title, link, description) -> RSS 2.0 document."""
    body = "".join(
        f"<item><title>{t}</title><link>{link}</link>"
        f"<description><![CDATA[{d}]]></description>"
        "<pubDate>Mon, 30 Nov 2026 12:00:00 GMT</pubDate></item>"
        for t, link, d in items
    )
    return (
        f'<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>{body}</channel></rss>'
    )


class FeedFetcher:
    """Serves one synthetic feed per URL; records every URL requested."""

    def __init__(self, feeds: dict[str, str]) -> None:
        self.feeds = feeds
        self.requested: list[str] = []

    async def fetch(self, url: str) -> FetchResult:
        self.requested.append(url)
        html = self.feeds.get(url)
        if html is None:
            return FetchResult(url=url, final_url=url, status_code=404, html="")
        return FetchResult(url=url, final_url=url, status_code=200, html=html)


class TestFeedAbstract:
    def test_strips_tags_and_entities(self):
        assert feed_abstract("<p>Rates <b>rise</b> &amp; fall</p>") == "Rates rise & fall"

    def test_removes_wordpress_footer(self):
        raw = "Lawmakers passed the bill. The post Bill passes appeared first on New York Post."
        assert feed_abstract(raw) == "Lawmakers passed the bill."

    def test_bounds_long_descriptions(self):
        raw = " ".join(f"w{i}" for i in range(500))
        out = feed_abstract(raw, max_words=20)
        assert len(out.split()) == 21  # 20 words + ellipsis marker
        assert out.endswith("…")

    def test_empty(self):
        assert feed_abstract("") == ""


class TestRssCollector:
    def _collector(self, items, publisher=WSJCollector):
        _section, url = publisher.rss_feeds[0]
        fetcher = FeedFetcher({url: _rss(items)})
        return RssCollector(publisher, fetcher=fetcher, per_request_delay=0.0), fetcher

    def test_identity_matches_the_publication(self):
        c, _ = self._collector([])
        assert c.source_name == "wsj"
        assert c.display_name == "Wall Street Journal"
        assert c.rss_feeds == WSJCollector.rss_feeds
        # Class-level feed list is untouched (instances shadow it).
        assert RssCollector.rss_feeds == []

    async def test_needs_no_authentication(self):
        c, _ = self._collector([])
        assert await c.check_authentication() == AuthStatus.NOT_APPLICABLE

    async def test_discovery_carries_the_abstract(self):
        c, _ = self._collector(
            [("Fed holds rates", "https://example.com/a", "<p>The Fed held rates steady.</p>")]
        )
        cands = await c.discover_articles(datetime.now(UTC), 10)
        assert len(cands) == 1
        assert cands[0].abstract == "The Fed held rates steady."
        assert cands[0].discovery_method == "rss"

    async def test_retrieval_makes_no_request(self):
        c, fetcher = self._collector([])
        cand = ArticleCandidate(
            source_name="wsj",
            headline="Fed holds rates",
            url="https://example.com/a",
            abstract="The Fed held rates steady.",
        )
        art = await c.retrieve_article(cand)
        assert fetcher.requested == []
        assert art.extraction_status == ExtractionStatus.EXTRACTED
        assert art.body_text == "The Fed held rates steady."
        assert art.word_count == 5
        assert art.content_hash
        assert is_abstract_only(art)
        assert art.extraction_notes == RSS_ABSTRACT_NOTE

    async def test_missing_abstract_falls_back_to_headline(self):
        c, _ = self._collector([])
        cand = ArticleCandidate(
            source_name="wsj", headline="Fed holds rates", url="https://e.com/a"
        )
        art = await c.retrieve_article(cand)
        assert art.extraction_status == ExtractionStatus.EXTRACTED
        assert art.body_text == "Fed holds rates"

    async def test_collect_end_to_end_requests_only_feeds(self):
        c, fetcher = self._collector(
            [
                ("Fed holds rates", "https://example.com/a", "Rates were unchanged."),
                ("Oil jumps", "https://example.com/b", "Crude rose 4%."),
            ]
        )
        result = await c.collect(datetime.now(UTC), 10)
        assert result.ok
        assert [a.headline for a in result.articles] == ["Fed holds rates", "Oil jumps"]
        assert set(fetcher.requested) <= {url for _, url in WSJCollector.rss_feeds}

    async def test_all_feeds_down_reports_network_failure_not_crash(self):
        c = RssCollector(NYPostCollector, fetcher=FeedFetcher({}), per_request_delay=0.0)
        result = await c.collect(datetime.now(UTC), 10)
        assert not result.ok
        assert "feed(s) failed" in result.safe_error_message


class TestRegistry:
    def test_one_collector_per_publication(self):
        collectors = make_rss_collectors(per_request_delay=0.0)
        assert [c.source_name for c in collectors] == [p.source_name for p in RSS_PUBLISHERS]
        assert {c.source_name for c in collectors} == {
            "wsj",
            "ny_times",
            "washington_post",
            "financial_times",
            "ny_post",
        }
        assert all(c.triage is None for c in collectors)

    def test_triage_factory_is_applied(self):
        sentinel = object()
        collectors = make_rss_collectors(per_request_delay=0.0, triage_for=lambda _: sentinel)
        assert all(c.triage is sentinel for c in collectors)


class TestPipelineRouting:
    @pytest.mark.parametrize("provider_name", ["offline", "mock"])
    def test_rss_mode_builds_five_feed_collectors(self, provider_name):
        from app.config import Settings
        from app.llm.factory import get_provider
        from app.pipeline import make_collectors

        settings = Settings(_env_file=None, collector="rss", llm_provider=provider_name)
        collectors = make_collectors(settings, synthetic=False, provider=get_provider(settings))
        assert all(isinstance(c, RssCollector) for c in collectors)
        assert len(collectors) == 5
        # No editorial judgment without a real LLM: feed order is kept.
        assert all(c.triage is None for c in collectors)

    def test_rss_mode_only_source(self):
        from app.config import Settings
        from app.pipeline import make_collectors

        settings = Settings(_env_file=None, collector="rss")
        collectors = make_collectors(settings, synthetic=False, only_source="ny_post")
        assert [c.source_name for c in collectors] == ["ny_post"]
