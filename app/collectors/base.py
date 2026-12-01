"""Source collector base.

Adapters conform to ``SourceCollector``. The base class implements layered
discovery (official RSS first, authenticated homepage second) and safe failure
behavior. Compliance guarantees live here:

- Only the user's own authorized access is used (httpx for public feeds,
  the user's persistent browser profile for subscriber pages).
- Auth walls, paywalls, and bot challenges are DETECTED and reported as
  AUTH_REQUIRED / ACCESS_DENIED — never bypassed.
- Polite pacing between requests; bounded retries; bounded concurrency.
"""

from __future__ import annotations

import asyncio
import calendar
import html
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import ClassVar, Protocol, runtime_checkable

import httpx

from app.domain.enums import ArticleType, AuthStatus, ErrorCategory, ExtractionStatus
from app.domain.models import ArticleCandidate, RetrievedArticle, SourceResult
from app.extraction import extract_article
from app.normalization import content_hash, normalize_url, word_count
from app.security.redaction import safe_error_message

logger = logging.getLogger(__name__)

USER_AGENT = "DimonBrief/0.1 (personal reading tool; local; contact: owner)"

# Feed descriptions are abstracts, not articles. Some feeds put far more in
# the description field (occasionally the whole story); the abstract is cut
# to this many words so feed-only mode never stores more than a summary.
MAX_ABSTRACT_WORDS = 120

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
# WordPress feeds (NY Post) append a boilerplate footer to every description.
_FEED_FOOTER_RE = re.compile(r"\s*The post .{0,300}? appeared first on .{0,80}?\.?\s*$", re.I)


def feed_abstract(raw: str, max_words: int = MAX_ABSTRACT_WORDS) -> str:
    """Plain-text, bounded version of an RSS ``<description>``/summary."""
    text = html.unescape(_TAG_RE.sub(" ", raw or ""))
    text = _WS_RE.sub(" ", text).strip()
    text = _FEED_FOOTER_RE.sub("", text).strip()
    words = text.split()
    if len(words) > max_words:
        text = " ".join(words[:max_words]).rstrip(",;:") + " …"
    return text


@runtime_checkable
class CandidateTriage(Protocol):
    """Editorial triage over discovered candidates: (pool, cap) -> chosen."""

    async def __call__(
        self, candidates: list[ArticleCandidate], cap: int
    ) -> list[ArticleCandidate]: ...


_PAYWALL_MARKERS = (
    "subscribe to continue",
    "subscription required",
    "sign in to continue",
    "log in to continue",
    "already a subscriber",
    "to continue reading",
    "unlock this article",
    "you have reached your article limit",
    "create a free account to continue",
)
_CHALLENGE_MARKERS = (
    "verify you are human",
    "are you a robot",
    "captcha",
    "unusual traffic",
    "access to this page has been denied",
)


@dataclass
class FetchResult:
    url: str
    final_url: str
    status_code: int
    html: str
    fetched_at: datetime = field(default_factory=lambda: datetime.now(UTC))


@runtime_checkable
class Fetcher(Protocol):
    """Retrieves a page as the user (httpx for public pages, Playwright
    persistent profile for subscriber pages). Injected for testability."""

    async def fetch(self, url: str) -> FetchResult: ...


# Statuses that mean "ask again shortly" rather than "here is your answer".
# A 4xx other than 429 is the server's final word and is never repeated.
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})


class HttpxFetcher:
    """Plain HTTP fetcher for public pages and feeds. No cookies, no identity
    spoofing — an honest user agent and normal requests.

    Transport errors and the retryable statuses (429 and the 5xx family) get
    bounded exponential backoff. A retryable status that survives every
    attempt is RETURNED rather than raised, so the caller can say which
    status left it empty-handed: on 2026-08-07 every New York Post feed came
    back empty inside one run and the source was reported as a layout change,
    because a momentary edge failure was neither retried nor named.
    """

    def __init__(
        self,
        timeout: float = 30.0,
        max_attempts: int = 3,
        backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 10.0,
    ) -> None:
        self._timeout = timeout
        self._max_attempts = max(1, max_attempts)
        self._backoff_seconds = max(0.0, backoff_seconds)
        self._max_backoff_seconds = max(0.0, max_backoff_seconds)

    async def _get(self, url: str) -> FetchResult:
        async with httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            response = await client.get(url)
        return FetchResult(
            url=url,
            final_url=str(response.url),
            status_code=response.status_code,
            html=response.text,
        )

    def _backoff_for(self, attempt: int) -> float:
        return min(self._backoff_seconds * (2 ** (attempt - 1)), self._max_backoff_seconds)

    async def fetch(self, url: str) -> FetchResult:
        last_result: FetchResult | None = None
        last_error: httpx.TransportError | None = None
        for attempt in range(1, self._max_attempts + 1):
            try:
                result = await self._get(url)
            except httpx.TransportError as exc:
                last_error = exc
            else:
                if result.status_code not in RETRYABLE_STATUSES:
                    return result
                last_result = result
            if attempt < self._max_attempts:
                await asyncio.sleep(self._backoff_for(attempt))
        if last_result is not None:
            return last_result
        raise last_error  # type: ignore[misc]  # unreachable unless a transport error occurred


def detect_access_problem(result: FetchResult) -> ErrorCategory | None:
    """Detect (never bypass) paywalls, auth redirects, challenges, rate limits."""
    if result.status_code in (401, 403):
        return ErrorCategory.ACCESS_DENIED
    if result.status_code == 429:
        return ErrorCategory.RATE_LIMITED
    lowered_url = result.final_url.lower()
    if any(seg in lowered_url for seg in ("/login", "/signin", "/sign-in", "/auth/", "idp.")):
        return ErrorCategory.AUTH_REQUIRED
    probe = result.html[:20000].lower()
    if any(marker in probe for marker in _CHALLENGE_MARKERS):
        return ErrorCategory.ACCESS_DENIED
    if any(marker in probe for marker in _PAYWALL_MARKERS):
        return ErrorCategory.AUTH_REQUIRED
    return None


@runtime_checkable
class SourceCollector(Protocol):
    source_name: str
    display_name: str
    verification_label: str

    async def check_authentication(self) -> AuthStatus: ...

    async def discover_articles(self, date: datetime, limit: int) -> list[ArticleCandidate]: ...

    async def retrieve_article(self, candidate: ArticleCandidate) -> RetrievedArticle: ...


class BaseCollector:
    """Shared implementation: RSS-first discovery, extraction, pacing."""

    source_name: str = "base"
    display_name: str = "Base"
    verification_label: str = "UNVERIFIED_PENDING_USER_AUTH"
    # (section, feed_url) pairs — official/public feeds only.
    rss_feeds: ClassVar[list[tuple[str, str]]] = []
    homepage_url: str = ""
    requires_auth_for_articles: bool = True
    opinion_url_hints: tuple[str, ...] = ("/opinion", "/opinions", "/editorial")

    # Discovery pool offered to editorial triage; the per-source article
    # limit still caps what gets retrieved in full.
    triage_pool_size: ClassVar[int] = 40

    def __init__(
        self,
        fetcher: Fetcher | None = None,
        article_fetcher: Fetcher | None = None,
        per_request_delay: float = 2.0,
        triage: CandidateTriage | None = None,
    ) -> None:
        self.feed_fetcher: Fetcher = fetcher or HttpxFetcher()
        # Article pages may need the authenticated browser profile.
        self.article_fetcher: Fetcher = article_fetcher or self.feed_fetcher
        self.per_request_delay = per_request_delay
        # Optional editorial triage over discovered candidates (metadata
        # only), the same Claude selection stage the Factiva papers get. A
        # triage failure falls back to heuristic order — it never takes the
        # source down.
        self.triage = triage
        # Why individual feeds came up empty on the last discovery pass, one
        # short note per failed feed. Carried into the run report so an
        # empty source explains itself without anyone opening the log file.
        self.discovery_notes: list[str] = []
        self._last_request = 0.0

    async def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.per_request_delay:
            await asyncio.sleep(self.per_request_delay - elapsed)
        self._last_request = time.monotonic()

    async def check_authentication(self) -> AuthStatus:
        """Heuristic: fetch the homepage through the article fetcher and look
        for access problems. Sources with public discovery report UNKNOWN
        until an article retrieval proves otherwise."""
        if not self.homepage_url:
            return AuthStatus.NOT_APPLICABLE
        try:
            result = await self.article_fetcher.fetch(self.homepage_url)
        except Exception:
            return AuthStatus.UNKNOWN
        problem = detect_access_problem(result)
        if problem in (ErrorCategory.AUTH_REQUIRED, ErrorCategory.ACCESS_DENIED):
            return AuthStatus.AUTH_REQUIRED
        return AuthStatus.AUTHENTICATED

    def classify_article_type(self, url: str, section: str) -> ArticleType:
        probe = f"{url} {section}".lower()
        if any(hint in probe for hint in self.opinion_url_hints):
            return ArticleType.OPINION
        if "live" in probe and ("blog" in probe or "updates" in probe):
            return ArticleType.LIVE_BLOG
        return ArticleType.REPORTING

    # Catch-all feeds whose section label carries no placement information.
    # A story deduped under one of these keeps the specific section it also
    # appears under (review #5: business stories deduped to "top" lost the
    # priority tag the displacement gate and triage quotas key off).
    catchall_sections: ClassVar[tuple[str, ...]] = ("top", "home", "homepage", "latest")

    async def discover_articles(self, date: datetime, limit: int) -> list[ArticleCandidate]:
        """RSS-first discovery. Feed position approximates prominence."""
        import feedparser

        self.discovery_notes = []
        by_link: dict[str, ArticleCandidate] = {}
        for section, feed_url in self.rss_feeds:
            await self._pace()
            try:
                result = await self.feed_fetcher.fetch(feed_url)
            except Exception as exc:
                self.discovery_notes.append(f"{section} feed: {safe_error_message(exc, limit=80)}")
                logger.warning(
                    "feed fetch failed for %s %s: %s",
                    self.source_name,
                    section,
                    safe_error_message(exc),
                )
                continue
            if result.status_code >= 400:
                self.discovery_notes.append(f"{section} feed: HTTP {result.status_code}")
                logger.warning(
                    "feed HTTP %d for %s %s", result.status_code, self.source_name, section
                )
                continue
            parsed = feedparser.parse(result.html)
            for position, entry in enumerate(parsed.entries[:40]):
                link = normalize_url(getattr(entry, "link", "") or "")
                title = (getattr(entry, "title", "") or "").strip()
                if not link or not title:
                    continue
                published = None
                published_parsed = getattr(entry, "published_parsed", None)
                if published_parsed:
                    published = datetime.fromtimestamp(calendar.timegm(published_parsed), tz=UTC)
                prominence = round(max(0.0, 1.0 - position / 40.0), 3)
                existing = by_link.get(link)
                if existing is not None:
                    # Same story in multiple feeds: keep the best prominence
                    # and the most specific section.
                    updates: dict[str, object] = {}
                    if (
                        existing.section in self.catchall_sections
                        and section not in self.catchall_sections
                    ):
                        updates["section"] = section
                        updates["article_type"] = self.classify_article_type(link, section)
                    if prominence > existing.prominence_score:
                        updates["prominence_score"] = prominence
                    if updates:
                        by_link[link] = existing.model_copy(update=updates)
                    continue
                by_link[link] = ArticleCandidate(
                    source_name=self.source_name,
                    headline=title,
                    url=link,
                    section=section,
                    byline=(getattr(entry, "author", "") or "").strip(),
                    published_at=published,
                    prominence_score=prominence,
                    article_type=self.classify_article_type(link, section),
                    discovery_method="rss",
                    abstract=feed_abstract(getattr(entry, "summary", "") or ""),
                )
        return self._capped_by_section(list(by_link.values()), limit)

    def _empty_discovery_diagnosis(self) -> tuple[ErrorCategory, str]:
        """Why discovery came up empty — the reason, not a guess.

        "Feeds may have moved" is a claim about the publisher's site, and it
        is only honest when the feeds answered normally and still carried
        nothing. Feeds that never answered are a network or rate-limit
        event: on 2026-08-07 all five New York Post feeds failed inside one
        run, the layout message went into the brief, and the feeds were
        healthy minutes later.
        """
        notes = self.discovery_notes
        if not notes:
            return (
                ErrorCategory.SOURCE_LAYOUT_CHANGED,
                f"No articles discovered for {self.display_name}; feeds may have moved.",
            )
        category = (
            ErrorCategory.RATE_LIMITED
            if any("HTTP 429" in note for note in notes)
            else ErrorCategory.NETWORK_FAILED
        )
        return (
            category,
            f"No articles discovered for {self.display_name}: {self._feed_failure_summary()}.",
        )

    def _feed_failure_summary(self) -> str:
        """ "2 of 5 feed(s) failed — top feed: HTTP 429; business feed: ..."."""
        detail = "; ".join(self.discovery_notes[:5])
        return f"{len(self.discovery_notes)} of {len(self.rss_feeds)} feed(s) failed — {detail}"

    def _capped_by_section(
        self, candidates: list[ArticleCandidate], limit: int
    ) -> list[ArticleCandidate]:
        """Round-robin the cap across sections in feed order.

        A global prominence sort ties every feed's lead story at 1.0 and used
        to break ties alphabetically, so which sections survived a small cap
        was arbitrary — review #5: the cap held NY Post's chip coverage out
        of the corpus entirely. Each section now gets its turn by prominence.
        """
        candidates.sort(key=lambda c: (-c.prominence_score, c.section, c.headline))
        if len(candidates) <= limit:
            return candidates
        by_section: dict[str, list[ArticleCandidate]] = {}
        for c in candidates:
            by_section.setdefault(c.section, []).append(c)
        section_order = list(dict.fromkeys([s for s, _ in self.rss_feeds] + list(by_section)))
        picked: list[ArticleCandidate] = []
        while len(picked) < limit:
            progressed = False
            for section in section_order:
                queue = by_section.get(section)
                if not queue:
                    continue
                picked.append(queue.pop(0))
                progressed = True
                if len(picked) >= limit:
                    break
            if not progressed:
                break
        picked.sort(key=lambda c: (-c.prominence_score, c.section, c.headline))
        return picked

    async def retrieve_article(self, candidate: ArticleCandidate) -> RetrievedArticle:
        """Retrieve and extract one article via the (possibly authenticated)
        article fetcher. Access problems become statuses, never bypasses."""
        await self._pace()
        base = RetrievedArticle(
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
        )
        try:
            result = await self.article_fetcher.fetch(candidate.url)
        except Exception as exc:
            base.extraction_status = ExtractionStatus.FAILED
            base.extraction_notes = f"network: {safe_error_message(exc)}"
            return base

        problem = detect_access_problem(result)
        if problem is not None:
            base.extraction_status = ExtractionStatus.SKIPPED
            base.extraction_notes = problem.value
            return base

        if result.status_code >= 500:
            # A server error that outlived every retry. Its page is an error
            # page, and running the extractor over it would report a thin
            # article instead of the outage that actually happened.
            base.extraction_status = ExtractionStatus.FAILED
            base.extraction_notes = f"network: HTTP {result.status_code}"
            return base

        extraction = extract_article(result.html, url=result.final_url)
        base.canonical_url = normalize_url(result.final_url) or candidate.url
        base.extraction_status = extraction.status
        base.extraction_notes = extraction.notes
        if extraction.status == ExtractionStatus.EXTRACTED:
            base.body_text = extraction.body_text
            base.word_count = word_count(extraction.body_text)
            base.content_hash = content_hash(extraction.body_text)
            if extraction.byline and not base.byline:
                base.byline = extraction.byline
            if extraction.detected_type != ArticleType.REPORTING:
                base.article_type = extraction.detected_type
        return base

    async def collect(self, date: datetime, limit: int) -> SourceResult:
        """Full collection for this source with safe failure semantics."""
        result = SourceResult(source_name=self.source_name)
        try:
            auth = await self.check_authentication()
            result.auth_status = auth
            if auth in (AuthStatus.AUTH_REQUIRED, AuthStatus.MFA_REQUIRED):
                result.error_category = ErrorCategory.AUTH_REQUIRED
                result.safe_error_message = (
                    f"{self.display_name} requires reauthentication. "
                    f"Run: python -m app.cli auth-init --source {self.source_name}"
                )
                return result

            pool_limit = limit if self.triage is None else max(limit, self.triage_pool_size)
            candidates = await self.discover_articles(date, pool_limit)
            if not candidates:
                result.error_category, result.safe_error_message = self._empty_discovery_diagnosis()
                return result
            result.discovery_method = candidates[0].discovery_method

            if self.triage is not None:
                try:
                    candidates = (await self.triage(candidates, limit))[:limit]
                except Exception as exc:
                    # Triage is quality, not availability: an LLM outage must
                    # never take a healthy source down (the Factiva rule).
                    logger.warning(
                        "candidate triage failed for %s (%s); using heuristic order",
                        self.source_name,
                        type(exc).__name__,
                    )
                    candidates = candidates[:limit]
                if not candidates:
                    result.error_category = ErrorCategory.EXTRACTION_FAILED
                    result.safe_error_message = (
                        f"Triage selected no articles for {self.display_name}."
                    )
                    return result
            else:
                candidates = candidates[:limit]

            auth_failures = 0
            for candidate in candidates:
                article = await self.retrieve_article(candidate)
                if article.extraction_status == ExtractionStatus.EXTRACTED:
                    result.articles.append(article)
                elif article.extraction_notes in (
                    ErrorCategory.AUTH_REQUIRED.value,
                    ErrorCategory.ACCESS_DENIED.value,
                ):
                    auth_failures += 1
                    # Persistent auth wall: stop hammering the source.
                    if auth_failures >= 3 and not result.articles:
                        result.auth_status = AuthStatus.AUTH_REQUIRED
                        result.error_category = ErrorCategory.AUTH_REQUIRED
                        result.safe_error_message = (
                            f"{self.display_name} articles are behind an access wall. "
                            f"Run: python -m app.cli auth-init --source {self.source_name}"
                        )
                        return result

            result.ok = bool(result.articles)
            if not result.ok and result.error_category is None:
                result.error_category = ErrorCategory.EXTRACTION_FAILED
                result.safe_error_message = (
                    f"No articles could be extracted for {self.display_name}."
                )
            elif result.ok and self.discovery_notes:
                # A source that survived on its remaining feeds is still a
                # source running on less than it should be. The run report
                # shows this; the brief does not (an OK source is OK).
                result.safe_error_message = self._feed_failure_summary()
        except Exception as exc:  # safe catch-all: one source never kills the run
            result.ok = False
            result.error_category = ErrorCategory.NETWORK_FAILED
            result.safe_error_message = safe_error_message(exc)
            logger.exception("collector failed for %s", self.source_name)
        return result
