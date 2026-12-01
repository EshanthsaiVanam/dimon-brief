"""The latest brief as a read-only JSON feed for the startup terminal.

The startup project's terminal (a separate local app) reads JSON panels with
a fixed contract, mirrored here so the brief can become a panel there without
either side guessing:

- success: ``{"ok": true, ..., "provenance": Provenance}``; failure:
  ``{"ok": false, "error": str}`` with no content, served as HTTP 200;
- ``items`` are ``NewsItem`` (title, link, published, source_key, source,
  region) — the articles the brief actually cites, http/https links only;
- ``sources`` are ``SourceOutcome`` (key, name, region, state, reason,
  fetched_at, age_seconds, latency_ms, count);
- every time is epoch seconds; ``freshness`` is "daily".

Read-only by construction: nothing here takes client input.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

PROVENANCE_SOURCE = "Dimon Brief"

# The papers the brief draws on, in the order the terminal should list them.
BRIEF_SOURCES: tuple[str, ...] = (
    "wsj",
    "ny_times",
    "washington_post",
    "financial_times",
    "ny_post",
)
_REGION = {"financial_times": "UK"}

# Inline citations: [label](https://...). Anything that is not http(s) —
# javascript:, relative paths, Factiva pseudo-targets — is never a link.
_CITATION_RE = re.compile(r"\[([^\]\n]{1,300})\]\((https?://[^)\s]+)\)")


@dataclass(frozen=True)
class ArticleRef:
    url: str
    headline: str
    published_at: datetime | None
    source_key: str
    source_name: str


@dataclass(frozen=True)
class SourceRef:
    key: str
    name: str
    last_success_at: datetime | None
    last_error_safe_message: str


def refused(error: str) -> dict[str, Any]:
    """The terminal's refusal shape: an error and nothing else."""
    return {"ok": False, "error": error}


def _epoch(moment: datetime | None) -> float | None:
    return moment.timestamp() if moment is not None else None


def _items(markdown: str, articles: list[ArticleRef]) -> list[dict[str, Any]]:
    by_url = {article.url: article for article in articles if article.url}
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for label, link in _CITATION_RE.findall(markdown):
        if link in seen:
            continue
        seen.add(link)
        article = by_url.get(link)
        source_key = article.source_key if article else ""
        items.append(
            {
                "title": article.headline if article else label.strip(),
                "link": link,
                "published": _epoch(article.published_at) if article else None,
                "source_key": source_key,
                "source": article.source_name if article else "",
                "region": _REGION.get(source_key, "US"),
            }
        )
    return items


def _outcomes(
    sources: list[SourceRef], items: list[dict[str, Any]], briefing_date: str, now: float
) -> list[dict[str, Any]]:
    cited: dict[str, int] = {}
    for item in items:
        cited[item["source_key"]] = cited.get(item["source_key"], 0) + 1
    outcomes = []
    for source in sources:
        fetched_at = _epoch(source.last_success_at)
        fresh = (
            source.last_success_at is not None
            and source.last_success_at.date().isoformat() >= briefing_date
        )
        count = cited.get(source.key, 0)
        ok = fresh or count > 0
        outcomes.append(
            {
                "key": source.key,
                "name": source.name,
                "region": _REGION.get(source.key, "US"),
                "state": "ok" if ok else "failed",
                "reason": None if ok else (source.last_error_safe_message or "not collected"),
                "fetched_at": fetched_at,
                "age_seconds": None if fetched_at is None else round(now - fetched_at),
                "latency_ms": None,
                "count": count,
            }
        )
    return outcomes


def build_brief_payload(
    *,
    briefing_date: str,
    title: str,
    status: str,
    word_count: int,
    read_minutes: int,
    generated_at: datetime,
    markdown: str,
    articles: list[ArticleRef],
    sources: list[SourceRef],
    now: float,
) -> dict[str, Any]:
    """The terminal payload for one brief. Pure: no I/O, no clock."""
    items = _items(markdown, articles)
    fetched_at = generated_at.timestamp()
    return {
        "ok": True,
        "brief_date": briefing_date,
        "title": title,
        "status": status,
        "word_count": word_count,
        "read_minutes": read_minutes,
        "markdown": markdown,
        "items": items,
        "sources": _outcomes(sources, items, briefing_date, now),
        "provenance": {
            "source": PROVENANCE_SOURCE,
            "freshness": "daily",
            "fetched_at": fetched_at,
            "age_seconds": round(now - fetched_at),
            "latency_ms": None,
            "served_at": now,
            "detail": f"{status} · {word_count} words",
        },
    }


def _utc(moment: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; they were stored as UTC."""
    from datetime import UTC

    if moment is None or moment.tzinfo is not None:
        return moment
    return moment.replace(tzinfo=UTC)


def load_latest_payload(now: float | None = None) -> dict[str, Any]:
    """Read the newest brief from the database and build its payload."""
    import time
    from pathlib import Path

    from sqlalchemy import desc, or_, select

    from app.database import models as db
    from app.database.engine import session_scope

    served_at = time.time() if now is None else now
    with session_scope() as session:
        brief = session.scalar(
            select(db.Briefing)
            .order_by(desc(db.Briefing.briefing_date), desc(db.Briefing.id))
            .limit(1)
        )
        if brief is None:
            return refused("no brief has been generated yet")
        md_path = Path(brief.markdown_path) if brief.markdown_path else None
        if md_path is None or not md_path.is_file():
            return refused("the latest brief's text is not available")
        markdown = md_path.read_text(encoding="utf-8")

        urls = sorted({link for _label, link in _CITATION_RE.findall(markdown)})
        rows = (
            session.execute(
                select(db.Article, db.Source)
                .join(db.Source, db.Article.source_id == db.Source.id)
                .where(or_(db.Article.url.in_(urls), db.Article.canonical_url.in_(urls)))
            ).all()
            if urls
            else []
        )
        articles: list[ArticleRef] = []
        for article, source in rows:
            for url in {article.url, article.canonical_url} & set(urls):
                articles.append(
                    ArticleRef(
                        url=url,
                        headline=article.headline,
                        published_at=_utc(article.published_at),
                        source_key=source.name,
                        source_name=source.display_name or source.name,
                    )
                )
        source_rows = {
            row.name: row
            for row in session.scalars(
                select(db.Source).where(db.Source.name.in_(BRIEF_SOURCES))
            ).all()
        }
        sources = [
            SourceRef(
                key=key,
                name=(source_rows[key].display_name or key) if key in source_rows else key,
                last_success_at=_utc(source_rows[key].last_success_at)
                if key in source_rows
                else None,
                last_error_safe_message=source_rows[key].last_error_safe_message
                if key in source_rows
                else "",
            )
            for key in BRIEF_SOURCES
        ]
        generated_at = _utc(brief.generated_at) or datetime.fromtimestamp(served_at)
        return build_brief_payload(
            briefing_date=brief.briefing_date,
            title=brief.title,
            status=brief.status,
            word_count=brief.word_count,
            read_minutes=brief.estimated_read_minutes,
            generated_at=generated_at,
            markdown=markdown,
            articles=articles,
            sources=sources,
            now=served_at,
        )
