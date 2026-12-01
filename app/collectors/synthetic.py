"""Synthetic collector: generates fixture articles for offline end-to-end runs
and tests. No network access. Verification label: SYNTHETIC."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.collectors.base import BaseCollector
from app.domain.enums import ArticleType, AuthStatus, ExtractionStatus
from app.domain.models import ArticleCandidate, RetrievedArticle
from app.normalization import content_hash, word_count

FIXTURES_PATH = (
    Path(__file__).resolve().parent.parent.parent / "tests" / "fixtures" / "synthetic_articles.json"
)


class SyntheticCollector(BaseCollector):
    source_name = "synthetic"
    display_name = "Synthetic Source"
    verification_label = "SYNTHETIC"
    requires_auth_for_articles = False

    def __init__(self, source_name: str = "synthetic", fixture_path: Path | None = None) -> None:
        super().__init__(fetcher=None, article_fetcher=None, per_request_delay=0.0)
        self.source_name = source_name
        self.display_name = source_name.replace("_", " ").title()
        self.fixture_path = fixture_path or FIXTURES_PATH
        self._articles: list[dict[str, Any]] = []

    def _load(self) -> list[dict[str, Any]]:
        if not self._articles:
            data = json.loads(self.fixture_path.read_text(encoding="utf-8"))
            self._articles = [a for a in data if a.get("source") == self.source_name]
        return self._articles

    async def check_authentication(self) -> AuthStatus:
        return AuthStatus.NOT_APPLICABLE

    async def discover_articles(self, date: datetime, limit: int) -> list[ArticleCandidate]:
        base_time = datetime.now(UTC) - timedelta(hours=3)
        candidates = []
        for i, art in enumerate(self._load()[:limit]):
            candidates.append(
                ArticleCandidate(
                    source_name=self.source_name,
                    headline=str(art["headline"]),
                    url=str(art["url"]),
                    section=str(art.get("section", "top")),
                    byline=str(art.get("byline", "")),
                    published_at=base_time - timedelta(minutes=13 * i),
                    prominence_score=float(art.get("prominence", 0.5)),
                    article_type=ArticleType(str(art.get("article_type", "reporting"))),
                    discovery_method="synthetic",
                )
            )
        return candidates

    async def retrieve_article(self, candidate: ArticleCandidate) -> RetrievedArticle:
        body = ""
        for art in self._load():
            if str(art["url"]) == candidate.url:
                body = str(art["body"])
                break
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
            discovery_method="synthetic",
            body_text=body,
            word_count=word_count(body),
            content_hash=content_hash(body) if body else "",
            extraction_status=ExtractionStatus.EXTRACTED if body else ExtractionStatus.FAILED,
            extraction_notes="synthetic fixture",
        )
