"""Source adapter behavior against synthetic fixture pages (no real articles)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import ClassVar

from app.collectors import COLLECTOR_CLASSES
from app.collectors.base import BaseCollector, FetchResult, detect_access_problem
from app.collectors.wsj import WSJCollector
from app.domain.enums import AuthStatus, ErrorCategory, ExtractionStatus

NOW = datetime(2026, 7, 27, 8, 0, tzinfo=UTC)

PARAGRAPH = (
    "Officials confirmed the agreement on Wednesday after months of negotiation, "
    "and analysts said the outcome would reshape expectations for the sector. "
)

RSS_FIXTURE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<title>Synthetic Feed</title>
<item>
  <title>Major Development in Financial Markets</title>
  <link>https://fixture.example/markets/major-development?utm_source=rss</link>
  <author>Test Author</author>
  <pubDate>Mon, 27 Jul 2026 06:00:00 GMT</pubDate>
</item>
<item>
  <title>Second Story on Policy</title>
  <link>https://fixture.example/policy/second-story</link>
  <pubDate>Mon, 27 Jul 2026 05:30:00 GMT</pubDate>
</item>
</channel></rss>
"""

ARTICLE_FIXTURE = f"""<html><head><title>Major Development in Financial Markets</title>
<meta name="author" content="Test Author"></head>
<body><nav>Home | Markets</nav>
<article><h1>Major Development in Financial Markets</h1>
<p>{PARAGRAPH}</p><p>{PARAGRAPH} Further detail followed in later statements.</p>
<p>{PARAGRAPH} The consequences will unfold over coming weeks, participants said.</p>
<p>{PARAGRAPH} A spokesperson declined to elaborate beyond the written statement.</p>
</article><footer>Subscribe</footer></body></html>
"""

PAYWALL_FIXTURE = """<html><head><title>Subscribe</title></head>
<body><h1>Subscribe to continue reading</h1>
<p>Already a subscriber? Sign in to continue.</p></body></html>
"""


class FakeFetcher:
    def __init__(self, pages: dict[str, FetchResult]) -> None:
        self.pages = pages
        self.requests: list[str] = []

    async def fetch(self, url: str) -> FetchResult:
        self.requests.append(url)
        if url in self.pages:
            return self.pages[url]
        return FetchResult(url=url, final_url=url, status_code=404, html="not found")


def ok(url: str, html: str, final_url: str | None = None, status: int = 200) -> FetchResult:
    return FetchResult(url=url, final_url=final_url or url, status_code=status, html=html)


class FixtureCollector(BaseCollector):
    source_name = "fixture"
    display_name = "Fixture Source"
    homepage_url = "https://fixture.example/"
    rss_feeds: ClassVar[list[tuple[str, str]]] = [("markets", "https://fixture.example/feed")]

    def __init__(self, fetcher: FakeFetcher) -> None:
        super().__init__(fetcher=fetcher, article_fetcher=fetcher, per_request_delay=0.0)


class TestAccessDetection:
    def test_login_redirect_detected(self):
        result = ok(
            "https://x.example/story",
            "<html></html>",
            final_url="https://x.example/login?next=story",
        )
        assert detect_access_problem(result) == ErrorCategory.AUTH_REQUIRED

    def test_paywall_marker_detected(self):
        assert (
            detect_access_problem(ok("https://x.example/s", PAYWALL_FIXTURE))
            == ErrorCategory.AUTH_REQUIRED
        )

    def test_http_403_detected(self):
        assert (
            detect_access_problem(ok("https://x.example/s", "", status=403))
            == ErrorCategory.ACCESS_DENIED
        )

    def test_rate_limit_detected(self):
        assert (
            detect_access_problem(ok("https://x.example/s", "", status=429))
            == ErrorCategory.RATE_LIMITED
        )

    def test_challenge_page_detected(self):
        html = "<html><body>Please verify you are human to continue.</body></html>"
        assert detect_access_problem(ok("https://x.example/s", html)) == ErrorCategory.ACCESS_DENIED

    def test_normal_page_passes(self):
        assert detect_access_problem(ok("https://x.example/s", ARTICLE_FIXTURE)) is None


class TestDiscoveryAndRetrieval:
    async def test_rss_discovery(self):
        fetcher = FakeFetcher(
            {
                "https://fixture.example/feed": ok("https://fixture.example/feed", RSS_FIXTURE),
                "https://fixture.example/": ok(
                    "https://fixture.example/", "<html><body>ok home</body></html>"
                ),
            }
        )
        collector = FixtureCollector(fetcher)
        candidates = await collector.discover_articles(NOW, limit=10)
        assert len(candidates) == 2
        first = candidates[0]
        assert first.headline == "Major Development in Financial Markets"
        assert "utm_source" not in first.url  # normalized
        assert first.discovery_method == "rss"
        assert first.prominence_score > candidates[1].prominence_score

    async def test_article_retrieval_and_extraction(self):
        url = "https://fixture.example/markets/major-development"
        fetcher = FakeFetcher(
            {
                "https://fixture.example/feed": ok("https://fixture.example/feed", RSS_FIXTURE),
                "https://fixture.example/": ok(
                    "https://fixture.example/", "<html><body>ok</body></html>"
                ),
                url: ok(url, ARTICLE_FIXTURE),
            }
        )
        collector = FixtureCollector(fetcher)
        candidates = await collector.discover_articles(NOW, limit=10)
        article = await collector.retrieve_article(candidates[0])
        assert article.extraction_status == ExtractionStatus.EXTRACTED
        assert "months of negotiation" in article.body_text
        assert article.content_hash
        assert article.word_count > 50

    async def test_paywalled_article_marked_not_bypassed(self):
        url = "https://fixture.example/markets/major-development"
        fetcher = FakeFetcher(
            {
                url: ok(url, PAYWALL_FIXTURE),
            }
        )
        collector = FixtureCollector(fetcher)
        from app.domain.models import ArticleCandidate

        candidate = ArticleCandidate(
            source_name="fixture", headline="X", url=url, discovery_method="rss"
        )
        article = await collector.retrieve_article(candidate)
        assert article.extraction_status == ExtractionStatus.SKIPPED
        assert article.extraction_notes == ErrorCategory.AUTH_REQUIRED.value
        assert article.body_text == ""

    async def test_auth_wall_stops_collection_with_auth_required(self):
        pages = {
            "https://fixture.example/feed": ok("https://fixture.example/feed", RSS_FIXTURE),
            "https://fixture.example/": ok(
                "https://fixture.example/", "<html><body>home ok</body></html>"
            ),
            "https://fixture.example/markets/major-development": ok(
                "https://fixture.example/markets/major-development", PAYWALL_FIXTURE
            ),
            "https://fixture.example/policy/second-story": ok(
                "https://fixture.example/policy/second-story", PAYWALL_FIXTURE
            ),
        }
        # Duplicate feed entries so there are >= 3 candidates hitting the wall.
        rss_many = RSS_FIXTURE.replace(
            "</channel>",
            """<item><title>Third Story Entirely Different</title>
            <link>https://fixture.example/third-story</link></item></channel>""",
        )
        pages["https://fixture.example/feed"] = ok("https://fixture.example/feed", rss_many)
        pages["https://fixture.example/third-story"] = ok(
            "https://fixture.example/third-story", PAYWALL_FIXTURE
        )
        collector = FixtureCollector(FakeFetcher(pages))
        result = await collector.collect(NOW, limit=10)
        assert result.ok is False
        assert result.error_category == ErrorCategory.AUTH_REQUIRED
        assert result.auth_status == AuthStatus.AUTH_REQUIRED
        assert "auth-init" in result.safe_error_message

    async def test_homepage_auth_wall_short_circuits(self):
        fetcher = FakeFetcher(
            {
                "https://fixture.example/": ok(
                    "https://fixture.example/", "", final_url="https://fixture.example/login"
                ),
            }
        )
        collector = FixtureCollector(fetcher)
        result = await collector.collect(NOW, limit=10)
        assert result.ok is False
        assert result.error_category == ErrorCategory.AUTH_REQUIRED
        assert fetcher.requests == ["https://fixture.example/"]  # no hammering

    async def test_network_failure_is_safe(self):
        class ExplodingFetcher:
            async def fetch(self, url: str) -> FetchResult:
                raise ConnectionError("dns failure with password=notreallyasecret1")

        collector = FixtureCollector(ExplodingFetcher())  # type: ignore[arg-type]
        result = await collector.collect(NOW, limit=5)
        assert result.ok is False
        assert "notreallyasecret1" not in result.safe_error_message


def make_feed(items: list[tuple[str, str]]) -> str:
    """RSS fixture from (title, link) pairs."""
    rows = "\n".join(
        f"<item><title>{title}</title><link>{link}</link>"
        f"<pubDate>Mon, 27 Jul 2026 06:00:00 GMT</pubDate></item>"
        for title, link in items
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<rss version='2.0'><channel><title>Feed</title>{rows}</channel></rss>"
    )


class MultiFeedCollector(BaseCollector):
    source_name = "fixture"
    display_name = "Fixture Source"
    homepage_url = "https://fixture.example/"
    rss_feeds: ClassVar[list[tuple[str, str]]] = [
        ("top", "https://fixture.example/feed/top"),
        ("business", "https://fixture.example/feed/business"),
    ]

    def __init__(self, fetcher: FakeFetcher) -> None:
        super().__init__(fetcher=fetcher, article_fetcher=fetcher, per_request_delay=0.0)


class TestFeedDedupeAndCap:
    """Review #5: NY Post chip coverage never reached the corpus — stories
    deduped under the catch-all 'top' feed lost their business section, and
    the prominence sort's alphabetical tie-break made the 10-slot cap
    arbitrary across sections."""

    async def test_dedupe_keeps_specific_section_and_best_prominence(self):
        story = "https://fixture.example/business/chip-rout"
        fetcher = FakeFetcher(
            {
                "https://fixture.example/feed/top": ok(
                    "https://fixture.example/feed/top",
                    make_feed([("Chip Rout Deepens", story)]),
                ),
                "https://fixture.example/feed/business": ok(
                    "https://fixture.example/feed/business",
                    make_feed(
                        [
                            ("Some Other Business Item", "https://fixture.example/business/other"),
                            ("Chip Rout Deepens", story),
                        ]
                    ),
                ),
            }
        )
        candidates = await MultiFeedCollector(fetcher).discover_articles(NOW, limit=10)
        chip = next(c for c in candidates if "chip-rout" in c.url)
        assert chip.section == "business"  # not deduped down to "top"
        assert chip.prominence_score == 1.0  # keeps the top-feed lead position

    async def test_cap_is_balanced_across_sections(self):
        top_items = [(f"Top Story {i:02d}", f"https://fixture.example/top/{i}") for i in range(8)]
        biz_items = [
            (f"Business Story {i:02d}", f"https://fixture.example/business/{i}") for i in range(8)
        ]
        fetcher = FakeFetcher(
            {
                "https://fixture.example/feed/top": ok(
                    "https://fixture.example/feed/top", make_feed(top_items)
                ),
                "https://fixture.example/feed/business": ok(
                    "https://fixture.example/feed/business", make_feed(biz_items)
                ),
            }
        )
        candidates = await MultiFeedCollector(fetcher).discover_articles(NOW, limit=6)
        assert len(candidates) == 6
        sections = [c.section for c in candidates]
        assert sections.count("business") == 3
        assert sections.count("top") == 3


class TestCandidateTriage:
    def _fetcher(self) -> FakeFetcher:
        url = "https://fixture.example/markets/major-development"
        return FakeFetcher(
            {
                "https://fixture.example/feed": ok("https://fixture.example/feed", RSS_FIXTURE),
                "https://fixture.example/": ok(
                    "https://fixture.example/", "<html><body>ok</body></html>"
                ),
                url: ok(url, ARTICLE_FIXTURE),
            }
        )

    async def test_triage_selection_limits_retrieval(self):
        async def keep_markets_only(candidates, cap):
            return [c for c in candidates if c.section == "markets"][:1]

        fetcher = self._fetcher()
        collector = FixtureCollector(fetcher)
        collector.triage = keep_markets_only
        result = await collector.collect(NOW, limit=10)
        assert result.ok
        assert len(result.articles) == 1
        # The second (policy) story was never retrieved.
        assert "https://fixture.example/policy/second-story" not in fetcher.requests

    async def test_triage_failure_falls_back_to_heuristic_order(self):
        async def broken(candidates, cap):
            raise RuntimeError("listing triage unavailable")

        collector = FixtureCollector(self._fetcher())
        collector.triage = broken
        result = await collector.collect(NOW, limit=10)
        assert result.ok  # an LLM outage never takes the source down
        assert result.articles


class TestAdapterRegistry:
    def test_all_five_adapters_registered(self):
        assert set(COLLECTOR_CLASSES) == {
            "ny_post",
            "washington_post",
            "ny_times",
            "wsj",
            "financial_times",
        }

    def test_adapters_declare_verification_label(self):
        for cls in COLLECTOR_CLASSES.values():
            assert cls.verification_label in (
                "VERIFIED",
                "PARTIALLY_VERIFIED",
                "UNVERIFIED_PENDING_USER_AUTH",
            )
            assert cls.rss_feeds, f"{cls.source_name} must declare discovery feeds"
            assert cls.homepage_url.startswith("https://")

    async def test_real_adapter_with_fixture_feed(self):
        """WSJ adapter logic (not the live site) against a fixture feed."""
        fetcher = FakeFetcher(
            {feed_url: ok(feed_url, RSS_FIXTURE) for _, feed_url in WSJCollector.rss_feeds}
        )
        collector = WSJCollector(fetcher=fetcher, article_fetcher=fetcher, per_request_delay=0.0)
        candidates = await collector.discover_articles(NOW, limit=10)
        assert candidates  # parses standard RSS
        assert all(c.source_name == "wsj" for c in candidates)
