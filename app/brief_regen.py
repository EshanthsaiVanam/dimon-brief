"""Regenerate today's brief from already-collected articles.

Loads today's articles (and any unexpired temporary text) from the database
and re-runs the post-collection pipeline stages. Articles whose temporary text
has been purged still work when the LLM cache holds their summaries.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.collectors.base import BaseCollector
from app.config import get_settings
from app.database import models as db
from app.database.engine import session_scope
from app.domain.enums import ArticleType, AuthStatus, ExtractionStatus, RunStatus
from app.domain.models import ArticleCandidate, RetrievedArticle

logger = logging.getLogger(__name__)


def is_synthetic_article(*urls: str) -> bool:
    """True when any URL marks the row as synthetic test data."""
    from app.briefing.validator import SYNTHETIC_URL_MARKER

    return any(SYNTHETIC_URL_MARKER in (url or "") for url in urls)


class StoredArticlesCollector(BaseCollector):
    """Serves previously collected articles from the database."""

    verification_label = "VERIFIED"  # data already collected locally

    def __init__(
        self, source_name: str, display_name: str, articles: list[RetrievedArticle]
    ) -> None:
        super().__init__(fetcher=None, article_fetcher=None, per_request_delay=0.0)
        self.source_name = source_name
        self.display_name = display_name
        self._articles = articles

    async def check_authentication(self) -> AuthStatus:
        return AuthStatus.NOT_APPLICABLE

    async def discover_articles(self, date: datetime, limit: int) -> list[ArticleCandidate]:
        return [
            ArticleCandidate(
                source_name=a.source_name,
                headline=a.headline,
                url=a.url,
                section=a.section,
                byline=a.byline,
                published_at=a.published_at,
                prominence_score=a.prominence_score,
                article_type=a.article_type,
                discovery_method=a.discovery_method,
            )
            for a in self._articles[:limit]
        ]

    async def retrieve_article(self, candidate: ArticleCandidate) -> RetrievedArticle:
        for a in self._articles:
            if a.url == candidate.url:
                return a
        raise KeyError(candidate.url)


def load_todays_articles(include_synthetic: bool = False) -> list[StoredArticlesCollector]:
    settings = get_settings()
    today = datetime.now(ZoneInfo(settings.app_timezone)).strftime("%Y-%m-%d")
    collectors: dict[str, StoredArticlesCollector] = {}
    with session_scope() as session:
        rows = session.scalars(
            select(db.Article)
            .join(db.Source)
            .where(db.Article.discovered_at >= f"{today} 00:00:00")
            .order_by(db.Article.prominence_score.desc())
        ).all()
        skipped_synthetic = 0
        for row in rows:
            if not include_synthetic and is_synthetic_article(row.url, row.canonical_url):
                # Synthetic dev-run fixtures share the date with real
                # articles; composing over them shipped fabricated stories
                # in a published brief (AI review, 07-28).
                skipped_synthetic += 1
                continue
            body = row.temp_content.text if row.temp_content else ""
            art = RetrievedArticle(
                source_name=row.source.name,
                headline=row.headline,
                url=row.url or row.canonical_url,
                canonical_url=row.canonical_url,
                section=row.section,
                byline=row.byline,
                published_at=row.published_at,
                article_type=ArticleType(row.article_type),
                prominence_score=row.prominence_score,
                # Keep how the article was ORIGINALLY discovered. Flattening it
                # to "database" made a regen disagree with the fresh run twice
                # over: `route_and_date` labelled every Factiva print article
                # "live/web" (the print-vs-intraday confusion of review #2),
                # and the edition filter could not tell a print edition from a
                # rolling feed at all.
                discovery_method=row.discovery_method or "database",
                body_text=body,
                word_count=row.word_count,
                content_hash=row.content_hash,
                extraction_status=ExtractionStatus.EXTRACTED,
            )
            if row.source.name not in collectors:
                collectors[row.source.name] = StoredArticlesCollector(
                    row.source.name, row.source.display_name or row.source.name, []
                )
            collectors[row.source.name]._articles.append(art)
        if skipped_synthetic:
            logger.warning(
                "excluded %d synthetic test article(s) from the regeneration corpus; "
                "run 'python -m app.cli purge-synthetic' to delete them",
                skipped_synthetic,
            )
    return list(collectors.values())


def load_stored_factiva_diagnostics(run_date: str) -> dict | None:
    """The ingestion diagnostics recorded by the collection that produced
    this date's corpus, or None when none were ever stored.

    The low-volume tier lets a source publish DEGRADED only when its
    ingestion verifiably resolved, which a regenerated run cannot observe —
    it never contacts Factiva. The collection run already persisted those
    diagnostics, so the regen reads the same evidence instead of guessing;
    the corpus count is still recounted fresh, so both paths reach the same
    verdict on the same day's data.

    Only this date's runs are considered — stale evidence is worse than
    none — and only runs that actually recorded a Factiva block, because
    every regen writes a run row of its own without one. Where a day holds
    several collections (a failed morning, then a re-collect, or a manual
    probe) the most recent wins; a probe reporting trouble can only make
    the gate stricter, never laxer.
    """
    with session_scope() as session:
        rows = session.scalars(
            select(db.CollectionRun)
            .where(db.CollectionRun.run_date == run_date)
            .order_by(db.CollectionRun.id.desc())
        ).all()
        for row in rows:
            try:
                metrics = json.loads(row.llm_metrics_json or "{}")
            except json.JSONDecodeError:
                continue
            if not isinstance(metrics, dict):
                continue
            factiva = metrics.get("factiva")
            # Connected-but-collected-nothing proves nothing about sections.
            if isinstance(factiva, dict) and factiva.get("editions"):
                return factiva
    return None


async def regenerate_brief() -> bool:
    from app.pipeline import run_daily

    collectors: list[BaseCollector] = list(load_todays_articles())
    if not collectors:
        print("No articles collected today. Run: python -m app.cli run-daily")
        return False
    outcome = await run_daily(collectors=collectors)
    print(f"Brief regenerated: run {outcome.run_id}, status {outcome.status.value}")
    return outcome.status != RunStatus.FAILED
