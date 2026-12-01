"""Feed-fetch resilience for the direct RSS sources.

Live incident 2026-08-07: all five New York Post feeds came up empty inside
one run, the source was reported FAILED (SOURCE_LAYOUT_CHANGED) with "feeds
may have moved", and the feeds answered normally minutes later. Two defects
behind one misleading line: a retryable HTTP status was never retried, and the
real reason never left the log file.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import ClassVar

import httpx
import pytest

from app.collectors.base import BaseCollector, FetchResult, HttpxFetcher
from app.domain.enums import ErrorCategory, ExtractionStatus
from app.domain.models import ArticleCandidate, RetrievedArticle

NOW = datetime(2026, 8, 7, 12, 0, tzinfo=UTC)

FEED_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel>
  <item><title>Chip rout deepens</title>
        <link>https://example.test/business/chips</link>
        <pubDate>Fri, 07 Aug 2026 11:00:00 GMT</pubDate></item>
  <item><title>Mayor announces subway deal</title>
        <link>https://example.test/us-news/subway</link>
        <pubDate>Fri, 07 Aug 2026 10:00:00 GMT</pubDate></item>
</channel></rss>"""

EMPTY_FEED_XML = '<?xml version="1.0"?><rss version="2.0"><channel></channel></rss>'


class ScriptedTransport:
    """Serves a scripted sequence of responses (or raises) per URL."""

    def __init__(self, script: list[object]) -> None:
        self.script = list(script)
        self.calls = 0

    async def handle(self, url: str) -> FetchResult:
        self.calls += 1
        step = self.script[min(self.calls - 1, len(self.script) - 1)]
        if isinstance(step, Exception):
            raise step
        status, body = step  # type: ignore[misc]
        return FetchResult(url=url, final_url=url, status_code=status, html=body)


class ScriptedFetcher:
    """A Fetcher whose answers are scripted per feed section."""

    def __init__(self, by_url: dict[str, list[object]], default: object | None = None) -> None:
        self.by_url = {url: ScriptedTransport(script) for url, script in by_url.items()}
        self.default = default
        self.requested: list[str] = []

    async def fetch(self, url: str) -> FetchResult:
        self.requested.append(url)
        transport = self.by_url.get(url)
        if transport is None:
            if self.default is None:
                return FetchResult(url=url, final_url=url, status_code=200, html=FEED_XML)
            transport = ScriptedTransport([self.default])
            self.by_url[url] = transport
        return await transport.handle(url)


class StubCollector(BaseCollector):
    """Discovery is the subject here, so retrieval is stubbed out: these
    tests are about which diagnosis an empty discovery earns."""

    source_name = "stub_post"
    display_name = "Stub Post"
    homepage_url = "https://example.test/"
    requires_auth_for_articles = False
    rss_feeds: ClassVar[list[tuple[str, str]]] = [
        ("top", "https://example.test/feed/"),
        ("business", "https://example.test/business/feed/"),
    ]

    async def retrieve_article(self, candidate) -> RetrievedArticle:
        return RetrievedArticle(
            source_name=self.source_name,
            headline=candidate.headline,
            url=candidate.url,
            canonical_url=candidate.url,
            section=candidate.section,
            body_text="Body text stands in for a real extraction.",
            word_count=7,
            extraction_status=ExtractionStatus.EXTRACTED,
        )


def make_collector(**by_url: list[object]) -> tuple[StubCollector, ScriptedFetcher]:
    """A collector whose feeds answer per script; the homepage always answers."""
    scripts: dict[str, list[object]] = {
        "https://example.test/": [(200, "<html><body>home</body></html>")],
    }
    for section, url in StubCollector.rss_feeds:
        scripts[url] = by_url.get(section, [(200, FEED_XML)])  # type: ignore[arg-type]
    fetcher = ScriptedFetcher(scripts)
    return StubCollector(fetcher=fetcher, per_request_delay=0.0), fetcher


class TestRetryableStatuses:
    """A 429 or a 5xx is a "come back in a moment", not an answer."""

    async def _fetch(self, script: list[object]) -> tuple[FetchResult, ScriptedTransport]:
        transport = ScriptedTransport(script)
        fetcher = HttpxFetcher(max_attempts=3, backoff_seconds=0.0)
        fetcher._get = transport.handle  # type: ignore[method-assign]
        return await fetcher.fetch("https://example.test/feed/"), transport

    @pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
    async def test_retryable_status_is_retried_until_it_succeeds(self, status: int):
        result, transport = await self._fetch([(status, ""), (200, FEED_XML)])
        assert result.status_code == 200
        assert transport.calls == 2

    async def test_transport_error_is_retried(self):
        result, transport = await self._fetch([httpx.ConnectError("no route"), (200, FEED_XML)])
        assert result.status_code == 200
        assert transport.calls == 2

    async def test_exhausted_retries_return_the_status_rather_than_crashing(self):
        """The caller records *which* status kept the source empty, so a
        rate limit is never reported as a moved feed."""
        result, transport = await self._fetch([(429, "")])
        assert result.status_code == 429
        assert transport.calls == 3

    async def test_exhausted_transport_errors_still_raise(self):
        with pytest.raises(httpx.ConnectError):
            await self._fetch([httpx.ConnectError("no route")])

    @pytest.mark.parametrize("status", [200, 301, 403, 404, 410])
    async def test_non_retryable_status_is_answered_once(self, status: int):
        result, transport = await self._fetch([(status, "")])
        assert result.status_code == status
        assert transport.calls == 1


class TestDiscoveryNotes:
    """Every feed that fails leaves a note naming the section and the cause."""

    async def test_a_failed_feed_is_recorded_with_its_status(self):
        collector, _ = make_collector(business=[(429, "")])
        await collector.discover_articles(NOW, 40)
        assert collector.discovery_notes == ["business feed: HTTP 429"]

    async def test_a_raising_feed_is_recorded_by_exception_type(self):
        collector, _ = make_collector(business=[httpx.ConnectError("no route")])
        await collector.discover_articles(NOW, 40)
        assert len(collector.discovery_notes) == 1
        assert "business feed: ConnectError" in collector.discovery_notes[0]

    async def test_healthy_feeds_leave_no_notes(self):
        collector, _ = make_collector()
        candidates = await collector.discover_articles(NOW, 40)
        assert candidates
        assert collector.discovery_notes == []

    async def test_notes_do_not_accumulate_across_calls(self):
        collector, _ = make_collector(business=[(503, ""), (200, FEED_XML)])
        await collector.discover_articles(NOW, 40)
        await collector.discover_articles(NOW, 40)
        assert collector.discovery_notes == []


class TestEmptyDiscoveryDiagnosis:
    """ "Feeds may have moved" is a claim about the publisher's site. It must
    only be made when the feeds actually answered and carried nothing."""

    async def test_all_feeds_rate_limited_reports_rate_limiting(self):
        collector, _ = make_collector(top=[(429, "")], business=[(429, "")])
        result = await collector.collect(NOW, 10)
        assert not result.ok
        assert result.error_category == ErrorCategory.RATE_LIMITED
        assert "HTTP 429" in result.safe_error_message
        assert "may have moved" not in result.safe_error_message

    async def test_all_feeds_unreachable_reports_a_network_failure(self):
        collector, _ = make_collector(
            top=[httpx.ConnectError("no route")],
            business=[httpx.ConnectError("no route")],
        )
        result = await collector.collect(NOW, 10)
        assert not result.ok
        assert result.error_category == ErrorCategory.NETWORK_FAILED
        assert "ConnectError" in result.safe_error_message

    async def test_server_errors_report_a_network_failure_naming_the_status(self):
        collector, _ = make_collector(top=[(503, "")], business=[(500, "")])
        result = await collector.collect(NOW, 10)
        assert result.error_category == ErrorCategory.NETWORK_FAILED
        assert "HTTP 503" in result.safe_error_message

    async def test_feeds_that_answered_but_carried_nothing_still_read_as_layout(self):
        collector, _ = make_collector(top=[(200, EMPTY_FEED_XML)], business=[(200, EMPTY_FEED_XML)])
        result = await collector.collect(NOW, 10)
        assert not result.ok
        assert result.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED
        assert "may have moved" in result.safe_error_message

    async def test_the_message_counts_how_many_feeds_failed(self):
        collector, _ = make_collector(top=[(429, "")], business=[(429, "")])
        result = await collector.collect(NOW, 10)
        assert "2 of 2" in result.safe_error_message


class TestPartialFeedFailure:
    """One feed down is a warning on a working source, not a failure — but it
    must be visible in the run report, not only in the log file."""

    async def test_the_source_still_succeeds(self):
        collector, _ = make_collector(business=[(429, "")])
        result = await collector.collect(NOW, 10)
        assert result.ok
        assert result.articles

    async def test_the_failed_feed_is_named_on_the_successful_result(self):
        collector, _ = make_collector(business=[(429, "")])
        result = await collector.collect(NOW, 10)
        assert "business feed: HTTP 429" in result.safe_error_message
        assert "1 of 2" in result.safe_error_message

    async def test_a_fully_healthy_source_carries_no_note(self):
        collector, _ = make_collector()
        result = await collector.collect(NOW, 10)
        assert result.ok
        assert result.safe_error_message == ""


class TestArticleServerErrors:
    """A retryable status that outlived every attempt is still a failure —
    running the extractor over the error page would report a thin article
    instead of the outage."""

    async def test_a_persistent_server_error_is_a_network_failure(self):
        fetcher = ScriptedFetcher(
            {
                "https://example.test/": [(200, "<html><body>home</body></html>")],
                "https://example.test/feed/": [(200, FEED_XML)],
                "https://example.test/business/feed/": [(200, FEED_XML)],
            },
            default=(503, "<html><body>Service Unavailable</body></html>"),
        )
        collector = BaseCollector(fetcher=fetcher, per_request_delay=0.0)
        collector.source_name = "stub_post"
        collector.display_name = "Stub Post"
        collector.rss_feeds = StubCollector.rss_feeds
        article = await collector.retrieve_article(
            ArticleCandidate(
                source_name="stub_post",
                headline="Chip rout deepens",
                url="https://example.test/business/chips",
                section="business",
            )
        )
        assert article.extraction_status == ExtractionStatus.FAILED
        assert article.extraction_notes == "network: HTTP 503"
