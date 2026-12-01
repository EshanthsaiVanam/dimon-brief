"""Daily-run orchestrator.

collect → normalize → dedupe → cluster → summarize → synthesize → rank →
compose → validate → render → persist. Any single source failing degrades
gracefully; the brief discloses missing sources.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.briefing import compose_brief, render_html, validate_brief
from app.briefing.composer import BriefContext, ClusterBundle, SourceHealth
from app.briefing.fallback import build_fallback_synthesis
from app.briefing.review import run_editorial_review
from app.clustering import cluster_articles
from app.collectors import COLLECTOR_CLASSES, BaseCollector, SyntheticCollector
from app.config import Settings, get_settings
from app.database import models as db
from app.database.engine import session_scope
from app.domain.enums import BriefingStatus, PipelineCheckpoint, RunStatus
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    RetrievedArticle,
    SourceResult,
)
from app.llm import LLMProvider, get_provider
from app.normalization import normalize_url
from app.ranking import rank_clusters
from app.summarization import summarize_article, synthesize_cluster
from app.summarization.batch import (
    BatchOutcome,
    summarize_articles_batched,
    synthesize_clusters_batched,
)

logger = logging.getLogger(__name__)

SYNTHETIC_SOURCE_NAMES = ["ny_post", "washington_post", "ny_times", "wsj", "financial_times"]


@dataclass
class RunOutcome:
    run_id: int
    status: RunStatus
    briefing_id: int | None = None
    briefing_status: BriefingStatus | None = None
    article_count: int = 0
    cluster_count: int = 0
    failed_sources: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    usage: dict[str, object] = field(default_factory=dict)
    degraded: bool = False
    checkpoint: str = ""
    resumed: bool = False
    # Nonsecret Factiva run stats (editions, counts, safe errors) for the
    # dashboard; empty when Factiva was not part of the run.
    factiva: dict[str, object] = field(default_factory=dict)


def _quality_scorecard(
    session: Session,
    run_id: int,
    settings: Settings,
    *,
    briefing_date: str,
    status: str,
    markdown: str,
    words: int,
    covered: int,
    results: list[SourceResult],
    bundles: list[ClusterBundle],
    review_outcome: object | None,
) -> list[str]:
    """Score the brief, save the scorecard, return its run-report lines.

    Diagnostics only: any failure here is logged and never sinks the run.
    """
    try:
        from app.briefing.grounding import corpus_from_bundles, find_ungrounded
        from app.quality.scorecard import (
            QualityThresholds,
            compute_scorecard,
            render_section,
            save_scorecard,
        )

        url_sources: dict[str, str] = {}
        for bundle in bundles:
            for article in bundle.cluster.articles:
                for url in (article.url, article.canonical_url):
                    if url:
                        url_sources[url] = article.source_name
        run_row = session.get(db.CollectionRun, run_id)
        duration = None
        if run_row is not None and run_row.started_at is not None:
            started = run_row.started_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            duration = (datetime.now(UTC) - started).total_seconds()
        card = compute_scorecard(
            briefing_date=briefing_date,
            status=status,
            markdown=markdown,
            words=words,
            stories_covered=covered,
            sources=sorted({r.source_name for r in results if r.ok and r.articles}),
            url_sources=url_sources,
            review_rounds=int(getattr(review_outcome, "rounds", 0) or 0),
            grounding_flags=len(find_ungrounded(markdown, corpus_from_bundles(bundles))),
            duration_seconds=duration,
            thresholds=QualityThresholds(
                min_words=settings.quality_min_words,
                max_words=settings.quality_max_words,
                min_stories=settings.quality_min_stories,
                max_stories=settings.quality_max_stories,
                min_citations_per_source=settings.quality_min_citations_per_source,
                max_review_rounds=settings.quality_max_review_rounds,
            ),
        )
        save_scorecard(settings.resolve(settings.reports_dir), card)
        for breach in card.breaches:
            _record_event(session, run_id, "warning", "quality", breach[:490])
        return render_section(card)
    except Exception as exc:
        logger.warning("quality scorecard failed: %s", type(exc).__name__)
        return []


async def _synthesis_fidelity(
    session: Session,
    run_id: int,
    bundles: list[ClusterBundle],
    provider: LLMProvider,
    degraded: bool,
) -> tuple[list[ClusterBundle], list[str]]:
    """Check each synthesis against its own articles (app/quality/fidelity.py).

    Returns the (possibly sanitized) bundles and run-report lines. Only
    unique_facts with an unsupported figure/quote are removed; no cluster is
    dropped. The sampled Claude spot-check is skipped in degraded mode (the
    syntheses are then deterministic digests of the summaries). Diagnostics
    only: any failure is logged and the bundles pass through unchanged.
    """
    try:
        from app.quality.fidelity import DEFAULT_LLM_SAMPLE, run_fidelity

        checked, report = await run_fidelity(
            bundles, provider, session, llm_sample=0 if degraded else DEFAULT_LLM_SAMPLE
        )
        for severity, message in report.events():
            _record_event(session, run_id, severity, "fidelity", message)
        logger.info("%s", report.summary_line())
        return checked, report.render_section()
    except Exception as exc:
        logger.warning("synthesis fidelity check failed: %s", type(exc).__name__)
        return bundles, []


def _factiva_stats(collectors: list[BaseCollector]):
    """Shared Factiva engine stats, when Factiva took part in this run."""
    for collector in collectors:
        engine = getattr(collector, "engine", None)
        if engine is not None and hasattr(engine, "stats"):
            return engine.stats
    return None


def _set_checkpoint(
    run_id: int, checkpoint: PipelineCheckpoint, session: Session | None = None
) -> None:
    """Persist the last completed stage — durable resume/observability marker.

    Pass the active session when called inside an open transaction (SQLite
    allows one writer at a time); otherwise a short-lived session is used.
    """
    if session is not None:
        run = session.get(db.CollectionRun, run_id)
        if run is not None:
            run.checkpoint = checkpoint.value
        session.commit()
    else:
        with session_scope() as scoped:
            run = scoped.get(db.CollectionRun, run_id)
            if run is not None:
                run.checkpoint = checkpoint.value
    logger.info(
        "checkpoint: %s", checkpoint.value, extra={"stage": checkpoint.value, "run_id": run_id}
    )


def abstract_mode_settings(settings: Settings, articles: list[RetrievedArticle]) -> Settings:
    """Length targets scaled for a corpus of feed abstracts (RSS mode).

    The full-text targets (3,000-3,800 words) assume whole articles. Asked to
    reach them from twenty-word abstracts, a writer can only pad or invent,
    so an all-abstract corpus gets the smaller RSS band for both the
    composition target and the quality scorecard. Mixed or full-text corpora
    are unchanged.
    """
    from app.collectors.rss import is_abstract_only

    if not articles or not all(is_abstract_only(a) for a in articles):
        return settings
    low, high = settings.rss_brief_target_min_words, settings.rss_brief_target_max_words
    return settings.model_copy(
        update={
            "brief_target_min_words": low,
            "brief_target_max_words": high,
            "quality_min_words": low,
            "quality_max_words": high,
        }
    )


def _mode_note(articles: list[RetrievedArticle], provider: LLMProvider) -> str:
    """Disclose a light brief in its own header: RSS abstracts, no LLM."""
    from app.collectors.rss import is_abstract_only

    parts: list[str] = []
    if articles and all(is_abstract_only(a) for a in articles):
        parts.append(
            "Light brief: built from public RSS headlines and abstracts, not full articles."
        )
    if provider.name == "offline":
        parts.append("Offline mode: extractive digest, no AI synthesis or editorial review.")
    return " ".join(parts)


def _local_today(settings: Settings) -> str:
    return datetime.now(ZoneInfo(settings.app_timezone)).strftime("%Y-%m-%d")


def _make_rss_triage(display_name: str, provider: LLMProvider, settings: Settings):
    """Claude triage closure for a direct RSS collector. Opens its own short
    DB session per call so selections cache like Factiva's do."""

    async def triage(candidates: list, cap: int) -> list:
        from app.database.engine import session_scope
        from app.summarization.selection import select_rss_candidates

        with session_scope() as session:
            return await select_rss_candidates(
                candidates, display_name, provider, session, settings, cap
            )

    return triage


def make_collectors(
    settings: Settings,
    synthetic: bool,
    only_source: str | None = None,
    provider: LLMProvider | None = None,
    factiva_engine: object | None = None,
) -> list[BaseCollector]:
    """Build the day's collectors according to the configured ingestion mode.

    ``factiva_primary`` (default): WSJ / NYT / Washington Post / FT come from
    one shared authenticated Factiva session; New York Post uses its direct
    adapter. Direct adapters for the Factiva-backed titles are constructed
    only when explicitly re-enabled — in particular no request is ever made to
    NYTimes.com in this mode.
    """
    if synthetic:
        collectors: list[BaseCollector] = [
            SyntheticCollector(name) for name in SYNTHETIC_SOURCE_NAMES
        ]
        if only_source:
            collectors = [c for c in collectors if c.source_name == only_source]
        return collectors

    from app.collectors.base import HttpxFetcher

    fetcher = HttpxFetcher(timeout=settings.request_timeout_seconds)

    if settings.collector == "rss":
        from app.collectors.rss import make_rss_collectors

        # Metadata-only triage when a real LLM is configured; the offline
        # and mock providers have no editorial judgment, so feed order is kept.
        def triage_for(display_name: str):
            if provider is None or provider.name in ("mock", "offline"):
                return None
            return _make_rss_triage(display_name, provider, settings)

        collectors = make_rss_collectors(
            fetcher=fetcher,
            per_request_delay=settings.per_source_delay_seconds,
            triage_for=triage_for,
        )
        if only_source:
            collectors = [c for c in collectors if c.source_name == only_source]
        return collectors

    collectors = []

    if settings.ingestion_mode == "factiva_primary" and settings.enable_factiva:
        collectors.extend(make_factiva_collectors(settings, provider, factiva_engine))

    for source_name, cls in COLLECTOR_CLASSES.items():
        if not settings.direct_enabled(source_name):
            continue
        # Direct RSS sources get the same Claude listing triage (metadata
        # only) as the Factiva papers. NY Post bypassing triage is how a
        # sports obituary out-competed its own chip coverage (review #5).
        # No provider -> heuristic order, exactly like Factiva's fallback.
        triage = (
            _make_rss_triage(cls.display_name, provider, settings)
            if provider is not None and source_name == "ny_post"
            else None
        )
        collectors.append(
            cls(
                fetcher=fetcher,
                per_request_delay=settings.per_source_delay_seconds,
                triage=triage,
            )
        )

    if only_source:
        if only_source in ("factiva", "all_factiva"):
            keys = set(settings.factiva_publication_keys)
            collectors = [c for c in collectors if getattr(c, "publication_key", None) in keys]
        else:
            collectors = [c for c in collectors if c.source_name == only_source]
    return collectors


def make_factiva_collectors(
    settings: Settings,
    provider: LLMProvider | None = None,
    engine: object | None = None,
    dry_run: bool = False,
    limit_per_publication: int | None = None,
) -> list[BaseCollector]:
    """Four publication views over one shared Factiva engine."""
    from app.collectors.factiva import FactivaCollector, FactivaPublicationCollector
    from app.database.engine import get_session_factory

    if engine is None:
        from app.collectors.factiva_browser import PlaywrightFactivaSource

        engine = FactivaCollector(
            settings=settings,
            page_source=PlaywrightFactivaSource(settings),
            provider=provider,
            session_factory=get_session_factory(),
            dry_run=dry_run,
            limit_per_publication=limit_per_publication,
        )
    assert isinstance(engine, FactivaCollector)
    return [FactivaPublicationCollector(engine, key) for key in settings.factiva_publication_keys]


def _get_or_create_source(session: Session, collector: BaseCollector) -> db.Source:
    source = session.scalar(select(db.Source).where(db.Source.name == collector.source_name))
    if source is None:
        source = db.Source(
            name=collector.source_name,
            display_name=collector.display_name,
            verification_label=collector.verification_label,
        )
        session.add(source)
        session.flush()
    return source


def _record_event(
    session: Session, run_id: int, severity: str, component: str, message: str
) -> None:
    session.add(
        db.RunEvent(
            run_id=run_id, severity=severity, component=component, safe_message=message[:500]
        )
    )


def persist_source_result(
    session: Session,
    run_id: int,
    collector: BaseCollector,
    result: SourceResult,
    settings: Settings,
) -> dict[str, int]:
    """Idempotently persist articles; returns url -> article_id mapping keys."""
    source = _get_or_create_source(session, collector)
    source.auth_status = result.auth_status.value
    now = datetime.now(UTC)
    if result.ok:
        source.last_success_at = now
        source.last_error_code = ""
        source.last_error_safe_message = ""
    else:
        source.last_failure_at = now
        source.last_error_code = result.error_category.value if result.error_category else ""
        source.last_error_safe_message = result.safe_error_message[:400]
        _record_event(
            session, run_id, "warning", collector.source_name, result.safe_error_message or "failed"
        )

    url_to_id: dict[str, int] = {}
    expiry = now + timedelta(hours=settings.temp_article_retention_hours)
    for art in result.articles:
        existing = session.scalar(
            select(db.Article).where(
                db.Article.source_id == source.id, db.Article.content_hash == art.content_hash
            )
        )
        if existing is not None:
            url_to_id[art.url] = existing.id
            continue
        row = db.Article(
            source_id=source.id,
            headline=art.headline[:512],
            byline=art.byline[:256],
            published_at=art.published_at,
            updated_at=art.updated_at,
            section=art.section[:128],
            article_type=art.article_type.value,
            url=art.url[:1024],
            canonical_url=normalize_url(art.canonical_url or art.url)[:1024],
            content_hash=art.content_hash,
            prominence_score=art.prominence_score,
            word_count=art.word_count,
            extraction_status=art.extraction_status.value,
            discovery_method=art.discovery_method,
            retrieved_at=now,
        )
        session.add(row)
        session.flush()
        session.add(
            db.TemporaryArticleContent(
                article_id=row.id, text=art.body_text, created_at=now, expires_at=expiry
            )
        )
        url_to_id[art.url] = row.id
    return url_to_id


def _previous_brief_titles(session: Session, briefing_date: str) -> set[str]:
    prev = session.scalars(
        select(db.StoryCluster)
        .join(db.CollectionRun, db.StoryCluster.run_id == db.CollectionRun.id)
        .where(db.CollectionRun.run_date < briefing_date)
        .order_by(db.CollectionRun.run_date.desc())
        .limit(60)
    ).all()
    return {c.canonical_title for c in prev}


async def _summarize_all(
    articles: list[RetrievedArticle],
    provider: LLMProvider,
    session: Session,
) -> dict[str, ArticleSummaryModel]:
    summaries: dict[str, ArticleSummaryModel] = {}

    async def one(article: RetrievedArticle) -> None:
        try:
            summaries[article.url] = await summarize_article(article, provider, session)
        except Exception as exc:
            logger.warning("summary failed for %s: %s", article.source_name, type(exc).__name__)

    await asyncio.gather(*(one(a) for a in articles))
    return summaries


# How far back a ROLLING feed's articles stay current, measured from its own
# newest item. 24h spans the previous evening's news cycle — the same cycle the
# morning's print editions report on — without reaching a genuinely stale day.
LIVE_FEED_RECENCY_HOURS = 24.0


def _as_utc(moment: datetime) -> datetime:
    """Naive timestamps are treated as UTC so comparisons never raise."""
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def filter_to_latest_editions(
    articles: list[RetrievedArticle],
    live_recency_hours: float = LIVE_FEED_RECENCY_HOURS,
) -> list[RetrievedArticle]:
    """Drop each source's stale articles, by the right rule for its kind.

    PRINT sources (Factiva) publish discrete editions. View All feeds and
    same-day reruns contribute rows from earlier ones (their accession ids
    carry the old dates), and a July-27 CRE story ran in the July-28 brief as
    though it were the day's news (AI review #4). For them: articles dated the
    source's newest edition day stay, older ones go. This also absorbs the
    NYT's print lag — its newest edition simply is its front page.

    ROLLING feeds (RSS) have no edition, and applying the edition rule to one
    is destructive. Its "newest day" is just whenever it last posted, so at a
    07:00 run a single overnight item makes today the newest day and the whole
    previous evening is discarded. On 2026-08-12 that dropped six of NY Post's
    ten articles — published 12:30-18:32 the day before, which is precisely
    the news cycle the morning's print editions were themselves covering — and
    left NY Post with one article, drafting the brief on the min-articles gate
    (also 08-09 and 08-11). Rolling feeds therefore keep a recency WINDOW
    measured back from their own newest article.

    Undated articles are always kept.
    """
    print_sources = {a.source_name for a in articles if a.discovery_method == "factiva"}
    newest_day: dict[str, date] = {}
    newest_at: dict[str, datetime] = {}
    for art in articles:
        if art.published_at is None:
            continue
        published = _as_utc(art.published_at)
        source = art.source_name
        day = published.date()
        if source not in newest_day or day > newest_day[source]:
            newest_day[source] = day
        if source not in newest_at or published > newest_at[source]:
            newest_at[source] = published

    window = timedelta(hours=max(0.0, live_recency_hours))
    kept: list[RetrievedArticle] = []
    dropped: dict[str, int] = {}
    for art in articles:
        source = art.source_name
        if art.published_at is None:
            kept.append(art)
            continue
        published = _as_utc(art.published_at)
        if source in print_sources:
            stale = source in newest_day and published.date() < newest_day[source]
        else:
            stale = source in newest_at and published < newest_at[source] - window
        if stale:
            dropped[source] = dropped.get(source, 0) + 1
            continue
        kept.append(art)
    for source, count in sorted(dropped.items()):
        if source in print_sources:
            logger.info(
                "excluding %d stale article(s) from %s (keeping its %s edition)",
                count,
                source,
                newest_day[source],
            )
        else:
            logger.info(
                "excluding %d article(s) from %s older than %.0fh before its newest (%s)",
                count,
                source,
                live_recency_hours,
                newest_at[source],
            )
    return kept


def _coverage_gaps(results: list[SourceResult], ranked: list, covered: list[int]) -> list[str]:
    """Priority stories displaced by lower-value content (AI review #3).

    Fires only when an *uncovered* cluster holding a source's front-page or
    business story outranks that source's weakest *covered* cluster — a
    priority story merely ranking below everything covered is editorial
    judgment, not a gap. (The first cut fired on any uncovered priority
    story and blocked a run over two NY Post business-feed items.)
    """
    from app.ranking.scorer import is_priority_article

    covered_set = set(covered)
    gaps: list[str] = []
    for r in results:
        if not r.ok or not r.articles:
            continue
        source = r.articles[0].source_name
        worst_covered: float | None = None
        best_uncovered: tuple[float, str] | None = None
        for i, (cluster, _signals, score) in enumerate(ranked):
            own = [a for a in cluster.articles if a.source_name == source]
            if not own:
                continue
            if i in covered_set:
                worst_covered = score if worst_covered is None else min(worst_covered, score)
            elif any(is_priority_article(a) for a in own) and (
                best_uncovered is None or score > best_uncovered[0]
            ):
                best_uncovered = (score, cluster.canonical_title)
        if best_uncovered is not None and (
            worst_covered is None or best_uncovered[0] > worst_covered
        ):
            gaps.append(
                f"{source}: front-page/business story outranks its covered "
                f"stories but was excluded: {best_uncovered[1][:70]}"
            )
    return gaps


def _ingestion_failure_note(
    source_name: str,
    results_by_source: dict[str, SourceResult],
    factiva: dict | None,
) -> str | None:
    """Machine-checkable ingestion diagnostics for a low-volume source.

    None means every configured channel verifiably resolved (low volume may
    publish with the DEGRADED label); a string names the failure (blocks).
    Unverifiable diagnostics — a Factiva-backed source with no edition
    stats, e.g. a regenerated run — also block: 'resolved successfully'
    must be provable, not assumed.
    """
    from app.collectors.factiva_config import SOURCE_TO_KEY

    key = SOURCE_TO_KEY.get(source_name)
    if key is None:
        # Direct RSS source: feed-level failures flip ok=False or set the
        # safe error; ok-and-clean is its verifiable healthy state.
        r = results_by_source.get(source_name)
        if r is not None and r.ok and not r.safe_error_message:
            return None
        return (r.safe_error_message if r else "") or "collector reported a problem"
    for edition in (factiva or {}).get("editions", []):
        if edition.get("publication_key") != key:
            continue
        if edition.get("sections_missing"):
            return "missing sections: " + ", ".join(edition["sections_missing"])
        if edition.get("safe_error"):
            return str(edition["safe_error"])
        return None
    return "collection diagnostics unavailable (regenerated run)"


def _ingestion_diagnostics(live: dict[str, object] | None, briefing_date: str) -> dict | None:
    """Which ingestion diagnostics the volume gate judges.

    A run that collected uses what it just observed. A regenerated run
    observed nothing, so it falls back to the diagnostics the collection
    that produced this corpus recorded — the same evidence, not an
    assumption. Nothing stored still means unavailable, which still blocks.
    """
    if live:
        return dict(live)
    from app.brief_regen import load_stored_factiva_diagnostics

    return load_stored_factiva_diagnostics(briefing_date)


def _low_volume_blockers(
    results: list[SourceResult],
    corpus_counts: Counter[str],
    factiva: dict | None,
    settings: Settings,
) -> list[str]:
    """Three-tier same-day volume gate (review round 8), counted on the
    post-filter corpus so fresh and regenerated runs agree:

    - below ``publish_min - 1``: blocks unconditionally;
    - exactly ``publish_min - 1`` (2 at the default 3): publishes with the
      DEGRADED footer label ONLY when ingestion diagnostics verifiably
      resolved; any detectable (or unverifiable) failure blocks;
    - at or above ``publish_min``: eligible for OK.
    """
    floor = settings.publish_min_articles_per_source - 1
    results_by_source = {r.source_name: r for r in results}
    blockers: list[str] = []
    for r in results:
        if not r.ok:
            continue
        reviewed = corpus_counts.get(r.source_name, 0)
        if reviewed < floor:
            blockers.append(
                f"{r.source_name}: only {reviewed} same-day article(s) in the "
                f"corpus (minimum {floor})"
            )
        elif reviewed < settings.publish_min_articles_per_source:
            note = _ingestion_failure_note(r.source_name, results_by_source, factiva)
            if note is not None:
                blockers.append(
                    f"{r.source_name}: low volume ({reviewed} same-day articles) "
                    f"with ingestion failure — {note}"
                )
    return blockers


def _source_participation_blockers(results: list[SourceResult], settings: Settings) -> list[str]:
    """Too few sources delivered at all: draft instead of publishing.

    The per-source gates deliberately exempt sources that failed outright —
    one paper going down must never stop the morning, it is disclosed. But
    nothing counted how many papers were left: on 2026-08-04 an expired
    Factiva session took out four of five and the brief published with "No
    blockers" on four articles from a single paper. This is that floor.
    """
    minimum = settings.publish_min_sources
    if minimum <= 0 or not results:
        return []
    delivering = [r.source_name for r in results if r.ok]
    if len(delivering) >= minimum:
        return []
    missing = sorted(r.source_name for r in results if not r.ok)
    return [
        f"only {len(delivering)} of {len(results)} sources delivered "
        f"(minimum {minimum}) — not processed: {', '.join(missing) or 'none'}"
    ]


def _representation_blockers(
    results: list[SourceResult],
    corpus_counts: Counter[str],
    covered_sources: set[str],
    settings: Settings,
) -> list[str]:
    """A healthy source with a real corpus but zero covered clusters blocks
    publication (review #7: FT delivered 13 articles and appeared nowhere —
    a five-paper brief silently shipping four fails its core promise)."""
    blockers: list[str] = []
    for r in results:
        count = corpus_counts.get(r.source_name, 0)
        if (
            r.ok
            and count >= settings.publish_min_articles_per_source
            and r.source_name not in covered_sources
        ):
            blockers.append(
                f"{r.source_name}: healthy source ({count} corpus articles) "
                "has zero covered clusters"
            )
    return blockers


async def run_daily(
    synthetic: bool = False,
    only_source: str | None = None,
    settings: Settings | None = None,
    collectors: list[BaseCollector] | None = None,
    provider: LLMProvider | None = None,
    resume: bool = False,
) -> RunOutcome:
    settings = settings or get_settings()
    settings.ensure_directories()
    briefing_date = _local_today(settings)
    provider = provider or get_provider(settings)

    resumed = False
    if resume and collectors is None:
        # Resume: reuse today's already-collected articles instead of
        # re-contacting sources. LLM stages resume automatically through the
        # item-level cache (completed batches cost zero calls).
        from app.brief_regen import is_synthetic_article, load_todays_articles

        stored = load_todays_articles(include_synthetic=True)
        if stored:
            urls = [a.url for c in stored for a in c._articles]
            if urls and all(is_synthetic_article(u) for u in urls):
                # A purely synthetic corpus is a synthetic dev run being
                # resumed; validation may cite it. A mixed corpus is a real
                # day with test leftovers — those must be excluded.
                synthetic = True
            elif any(is_synthetic_article(u) for u in urls):
                stored = load_todays_articles()
        if stored:
            collectors = list(stored)
            resumed = True
            logger.info("resuming from %d stored sources for %s", len(stored), briefing_date)
        else:
            logger.info("nothing to resume for %s; running full collection", briefing_date)
    collectors = (
        collectors
        if collectors is not None
        else make_collectors(settings, synthetic, only_source, provider=provider)
    )

    with session_scope() as session:
        run = db.CollectionRun(run_date=briefing_date, status=RunStatus.RUNNING.value)
        session.add(run)
        session.flush()
        run_id = run.id

    outcome = RunOutcome(run_id=run_id, status=RunStatus.RUNNING, resumed=resumed)

    # --- Collection (sources independent; one failure never aborts the run) ---
    results: list[SourceResult] = []
    for collector in collectors:
        # The NY Post's RSS bypasses editorial triage, so at the shared limit
        # it dominated the corpus (30 of the first brief's 69 articles).
        per_source_limit = (
            settings.ny_post_max_articles
            if collector.source_name == "ny_post"
            else settings.max_articles_per_source
        )
        logger.info("collecting %s", collector.source_name, extra={"stage": "collect"})
        result = await collector.collect(datetime.now(UTC), per_source_limit)
        results.append(result)
        if not result.ok:
            outcome.failed_sources.append(collector.source_name)
            outcome.messages.append(result.safe_error_message)

    factiva_stats = _factiva_stats(collectors)
    if factiva_stats is not None and factiva_stats.connected:
        # Factiva's internal stages all completed inside the shared session.
        _set_checkpoint(run_id, PipelineCheckpoint.FACTIVA_LISTINGS_COMPLETE)
        _set_checkpoint(run_id, PipelineCheckpoint.FACTIVA_SELECTION_COMPLETE)
        if factiva_stats.total_extracted:
            _set_checkpoint(run_id, PipelineCheckpoint.FACTIVA_EXTRACTION_COMPLETE)
        outcome.factiva = factiva_stats.model_dump(mode="json")

    all_articles: list[RetrievedArticle] = []
    for r in results:
        all_articles.extend(r.articles)
    # Some stored articles carry a drn pseudo-href ("https:archive.
    # newsarticle.X") instead of a real URL. Repair them into viewer URLs at
    # intake so allowed citations, validation, and the per-source gate all
    # see the same citable link (run 17: WaPo's only citations were
    # pseudo-hrefs — invisible to the link regex — and blocked publishing).
    from app.normalization import repair_citation_url

    for art in all_articles:
        art.url = repair_citation_url(art.url)
        if art.canonical_url:
            art.canonical_url = repair_citation_url(art.canonical_url)
    if not synthetic:
        # Sources without editorial triage (RSS) can deliver shopping and
        # celebrity items straight into the corpus; drop what no substantive
        # topic redeems, and say so.
        from app.ranking.scorer import is_off_topic_article

        off_topic = [a for a in all_articles if is_off_topic_article(a.headline, a.body_text)]
        for art in off_topic:
            logger.info(
                "excluding off-topic article from %s: %s", art.source_name, art.headline[:90]
            )
        if off_topic:
            dropped_urls = {a.url for a in off_topic}
            all_articles = [a for a in all_articles if a.url not in dropped_urls]
        all_articles = filter_to_latest_editions(all_articles)
    all_articles = all_articles[: settings.max_total_articles]
    settings = abstract_mode_settings(settings, all_articles)

    with session_scope() as session:
        for collector, result in zip(collectors, results, strict=True):
            persist_source_result(session, run_id, collector, result, settings)
        if factiva_stats is not None:
            for edition in factiva_stats.editions:
                if edition.safe_error:
                    _record_event(
                        session,
                        run_id,
                        "warning",
                        "factiva",
                        f"{edition.publication_key}: {edition.safe_error}",
                    )
            if factiva_stats.safe_error:
                _record_event(session, run_id, "warning", "factiva", factiva_stats.safe_error)

    if not all_articles:
        with session_scope() as session:
            run_row = session.get(db.CollectionRun, run_id)
            assert run_row is not None
            run_row.status = RunStatus.FAILED.value
            run_row.completed_at = datetime.now(UTC)
            run_row.error_summary = "no articles collected from any source"
        outcome.status = RunStatus.FAILED
        outcome.messages.append("No articles collected from any source.")
        return outcome

    _set_checkpoint(run_id, PipelineCheckpoint.COLLECTION_COMPLETE)
    _set_checkpoint(run_id, PipelineCheckpoint.EXTRACTION_COMPLETE)

    # --- Clustering (includes exact dedup) ---
    clusters = cluster_articles(
        all_articles,
        same_event_threshold=settings.cluster_same_event_threshold,
        ambiguous_low=settings.cluster_ambiguous_low,
    )
    outcome.article_count = len(all_articles)
    outcome.cluster_count = len(clusters)
    _set_checkpoint(run_id, PipelineCheckpoint.DEDUPLICATION_COMPLETE)
    _set_checkpoint(run_id, PipelineCheckpoint.CLUSTERING_COMPLETE)

    degraded_reason = ""

    # --- Summarization + synthesis + ranking + composition ---
    with session_scope() as session:
        summary_outcome = BatchOutcome()
        if provider.supports_batching:
            summaries, summary_outcome = await summarize_articles_batched(
                all_articles, provider, session, settings
            )
            if summary_outcome.unavailable_reason:
                degraded_reason = summary_outcome.unavailable_reason
        else:
            summaries = await _summarize_all(all_articles, provider, session)

        if not summaries:
            # Name the cause. A provider that declared itself unavailable says
            # so; otherwise the first classified chunk failure explains it. The
            # bare words "LLM failure" left the 2026-08-10 outage undiagnosable
            # after the fact — the category existed and was simply dropped.
            summary_failure = (
                degraded_reason or summary_outcome.failure_reason or "LLM failure (uncategorized)"
            )
            run_row = session.get(db.CollectionRun, run_id)
            assert run_row is not None
            run_row.status = RunStatus.FAILED.value
            run_row.completed_at = datetime.now(UTC)
            run_row.error_summary = f"no article summaries produced ({summary_failure})"
            run_row.llm_metrics_json = json.dumps(provider.tracker.summary(), default=str)
            _record_event(
                session,
                run_id,
                "error",
                "llm",
                f"no article summaries produced after {summary_outcome.failed_batches} "
                f"failed batch attempt(s): {summary_failure}",
            )
            outcome.status = RunStatus.FAILED
            outcome.messages.append(f"No article summaries could be produced: {summary_failure}.")
            outcome.usage = provider.tracker.summary()
            return outcome
        _set_checkpoint(run_id, PipelineCheckpoint.ARTICLE_SUMMARIES_COMPLETE, session)

        previous_titles = _previous_brief_titles(session, briefing_date)
        ranked = rank_clusters(
            clusters,
            weights=settings.ranking_weights,
            previously_covered_titles=previous_titles,
        )
        _set_checkpoint(run_id, PipelineCheckpoint.RANKING_COMPLETE, session)

        # --- Cluster synthesis (batched when supported), degraded fallback ---
        # Synthesize only what the brief can cover: the top-ranked clusters
        # up to the budget, plus each source's best cluster when it would
        # otherwise be absent (representation floor). Synthesizing all 63 of
        # the first live run's clusters cost ~13 minutes of Claude time for
        # prose that was never used.
        from app.ranking.scorer import covered_cluster_indices

        covered = covered_cluster_indices(
            ranked,
            max(1, settings.brief_max_story_clusters),
            settings.brief_min_clusters_per_source,
        )
        ranked_clusters = [ranked[i][0] for i in covered]
        syntheses: dict[int, ClusterSynthesisModel] = {}
        synth_outcome = BatchOutcome()
        if not degraded_reason:
            if provider.supports_batching:
                batch_syntheses, synth_outcome = await synthesize_clusters_batched(
                    ranked_clusters, summaries, provider, session, settings
                )
                syntheses = dict(batch_syntheses)
                if synth_outcome.unavailable_reason:
                    degraded_reason = synth_outcome.unavailable_reason
            else:
                for idx, cluster in enumerate(ranked_clusters):
                    try:
                        syntheses[idx] = await synthesize_cluster(
                            cluster, summaries, provider, session
                        )
                    except Exception as exc:
                        if getattr(exc, "provider_unavailable", False):
                            degraded_reason = getattr(exc, "safe_message", "LLM unavailable")
                            break
                        logger.warning("synthesis failed for cluster: %s", type(exc).__name__)
                        _record_event(
                            session,
                            run_id,
                            "warning",
                            "synthesis",
                            f"cluster synthesis failed: {cluster.canonical_title[:100]}",
                        )

        degraded = bool(degraded_reason)
        if degraded and not settings.enable_degraded_brief:
            run_row = session.get(db.CollectionRun, run_id)
            assert run_row is not None
            run_row.status = RunStatus.FAILED.value
            run_row.completed_at = datetime.now(UTC)
            run_row.error_summary = (
                f"LLM unavailable and degraded briefs disabled: {degraded_reason}"
            )
            run_row.llm_metrics_json = json.dumps(provider.tracker.summary(), default=str)
            outcome.status = RunStatus.FAILED
            outcome.messages.append(f"Claude unavailable: {degraded_reason}")
            outcome.usage = provider.tracker.summary()
            return outcome
        if degraded:
            _record_event(
                session,
                run_id,
                "warning",
                "llm",
                f"degraded mode: {degraded_reason}"[:490],
            )
            outcome.messages.append(f"Degraded brief: {degraded_reason}")

        # Synthesis results are keyed by position in the covered subset; map
        # them back to their rank positions before building bundles.
        syntheses_by_rank = {covered[sub_idx]: syn for sub_idx, syn in syntheses.items()}
        bundles: list[ClusterBundle] = []
        for idx, (cluster, signals, score) in enumerate(ranked):
            synthesis = syntheses_by_rank.get(idx)
            if synthesis is None and degraded:
                # Deterministic digest from validated cached summaries only.
                synthesis = build_fallback_synthesis(cluster, summaries)
            if synthesis is None:
                continue
            bundles.append(
                ClusterBundle(
                    cluster=cluster,
                    synthesis=synthesis,
                    signals=signals,
                    score=score,
                    summaries={u: s for u, s in summaries.items() if u in cluster.similarities},
                )
            )
        _set_checkpoint(run_id, PipelineCheckpoint.CLUSTER_SYNTHESIS_COMPLETE, session)

        if not bundles:
            synth_failure = (
                f" — cluster synthesis: {synth_outcome.failure_reason}"
                if synth_outcome.failure_reason
                else ""
            )
            run_row = session.get(db.CollectionRun, run_id)
            assert run_row is not None
            run_row.status = RunStatus.FAILED.value
            run_row.completed_at = datetime.now(UTC)
            run_row.error_summary = (
                f"no publishable clusters (insufficient validated content){synth_failure}"
            )
            run_row.llm_metrics_json = json.dumps(provider.tracker.summary(), default=str)
            outcome.status = RunStatus.FAILED
            outcome.messages.append("Insufficient validated content for any brief.")
            outcome.usage = provider.tracker.summary()
            return outcome

        # --- Synthesis fidelity: syntheses vs their own source articles ---
        # Before anyone writes from them: nothing downstream checks a
        # synthesis against the articles (grounding and review both trust
        # it). Flags become "fidelity" run events; never sinks the run.
        bundles, fidelity_lines = await _synthesis_fidelity(
            session, run_id, bundles, provider, degraded
        )

        corpus_counts = Counter(a.source_name for a in all_articles)
        covered_sources = {s for i in covered for s in ranked[i][0].sources}
        health = [
            SourceHealth(
                source_name=r.source_name,
                ok=r.ok,
                auth_status=r.auth_status,
                reviewed_count=corpus_counts.get(r.source_name, 0),
                collected_count=len(r.articles),
                error_category=r.error_category,
                safe_message=r.safe_error_message,
                represented_in_covered=r.source_name in covered_sources,
                low_volume=(
                    settings.publish_min_articles_per_source > 0
                    and corpus_counts.get(r.source_name, 0)
                    < settings.publish_min_articles_per_source
                ),
            )
            for r in results
        ]
        ctx = BriefContext(
            briefing_date=datetime.now(ZoneInfo(settings.app_timezone)),
            bundles=bundles,
            source_health=health,
            articles_reviewed=len(all_articles),
            previous_titles=previous_titles,
            words_per_minute=settings.reading_words_per_minute,
            target_min_words=settings.brief_target_min_words,
            target_max_words=settings.brief_target_max_words,
            # The floor may promote clusters past the base budget; the
            # composer must not slice the promoted ones back off.
            max_story_clusters=max(settings.brief_max_story_clusters, len(covered)),
            clusters_identified=len(clusters),
            degraded=degraded,
            degraded_reason=degraded_reason[:200],
            mode_note=_mode_note(all_articles, provider),
        )

        # The offline (no-LLM) provider writes no prose and judges nothing:
        # it always gets the deterministic digest, and there is no editorial
        # reviewer to run. Deterministic validation and grounding still gate.
        offline = provider.name == "offline"
        narrative_style = settings.brief_style == "narrative" and not offline
        review_enabled = settings.claude_enable_final_review and not offline

        def compose_digest() -> tuple[str, str, int, int]:
            return compose_brief(ctx)

        async def compose_once(revision_notes: list[str]) -> tuple[str, str, int, int]:
            if not narrative_style or degraded:
                return compose_digest()
            # One Opus-written article. Any failure falls back to the
            # deterministic digest rather than losing the day's brief.
            from app.briefing.narrative import compose_narrative_brief

            try:
                return await compose_narrative_brief(
                    ctx, provider, session, revision_notes=revision_notes
                )
            except Exception as exc:
                logger.warning(
                    "narrative composition failed (%s); falling back to the digest",
                    type(exc).__name__,
                )
                _record_event(
                    session,
                    run_id,
                    "warning",
                    "composition",
                    f"narrative composition failed ({type(exc).__name__}); digest used",
                )
                return compose_digest()

        # Compose → review, with one recomposition when the reviewer rejects
        # the narrative outright: a fresh article written under the reviewer's
        # required corrections beats a failed line-level patch (run 13: the
        # bounded correction broke citations and the day ended in DRAFT).
        review_publishable = True
        review_note = ""
        revision_notes: list[str] = []
        review_outcome = None
        # What the writer was given — every figure and quotation in the
        # brief must be found in it (deterministic, before the reviewer).
        from app.briefing.grounding import corpus_from_bundles, find_ungrounded

        grounding_corpus = corpus_from_bundles(bundles)
        for composition_attempt in range(2):
            markdown, exec_summary, words, minutes = await compose_once(revision_notes)
            if composition_attempt == 0:
                _set_checkpoint(run_id, PipelineCheckpoint.COMPOSITION_COMPLETE, session)
            if not (review_enabled and not degraded):
                break
            review = await run_editorial_review(
                markdown,
                bundles,
                provider,
                validator=lambda md: validate_brief(md, ctx, allow_synthetic=synthetic),
                session=session,
                max_rounds=max(0, settings.claude_review_max_rounds),
                grounding=lambda md: find_ungrounded(md, grounding_corpus),
            )
            review_outcome = review
            # The loop explains itself: every rejected correction's reason and
            # the rounds it took land in the run's events and report.
            for reason in review.validation_failures[:10]:
                _record_event(
                    session,
                    run_id,
                    "warning",
                    "editorial_review",
                    f"correction rejected by validation: {reason}"[:490],
                )
            if review.rounds:
                _record_event(
                    session,
                    run_id,
                    "info",
                    "editorial_review",
                    f"review loop: {review.rounds} correction round(s); "
                    f"{'passed' if review.publishable else 'still rejected'}",
                )
            markdown = review.markdown
            review_publishable = review.publishable
            if review.findings is not None:
                # Reviewer findings live in run diagnostics and validation
                # notes — NEVER inside the public brief (review #5: a
                # reviewer disclaimer was laundered into published copy).
                for issue in review.findings.required_corrections[:10]:
                    _record_event(session, run_id, "warning", "editorial_review", issue[:490])
                if not review.findings.publishable:
                    issues = review.findings.required_corrections[:5]
                    review_note = "editorial review: " + "; ".join(issues)[:400]
            for name in review.unchecked_clusters:
                _record_event(
                    session,
                    run_id,
                    "warning",
                    "editorial_review",
                    f"covered cluster not confirmed by review: {name}"[:490],
                )
            if review.corrected:
                from app.normalization import estimate_read_minutes

                words = len(markdown.split())
                minutes = estimate_read_minutes(words, settings.reading_words_per_minute)
                _record_event(session, run_id, "info", "editorial_review", "correction applied")
            if review.skipped_reason:
                _record_event(session, run_id, "warning", "editorial_review", review.skipped_reason)
                if not review_publishable and not review_note:
                    # An unreviewed or partially reviewed brief is delivered
                    # only as a draft; say why in the validation notes.
                    review_note = f"editorial review incomplete: {review.skipped_reason}"
                    outcome.messages.append(review_note)
            if (
                review_publishable
                or not narrative_style
                or degraded
                or composition_attempt > 0
                or review.findings is None
                or not review.findings.required_corrections
            ):
                break
            revision_notes = review.findings.required_corrections[:8]
            logger.info(
                "recomposing the article under %d reviewer corrections", len(revision_notes)
            )
            _record_event(
                session,
                run_id,
                "info",
                "composition",
                f"recomposing under {len(revision_notes)} reviewer corrections",
            )
        _set_checkpoint(run_id, PipelineCheckpoint.EDITORIAL_REVIEW_COMPLETE, session)

        # --- Deterministic roundup: breadth for uncovered priority stories ---
        # Appended AFTER the review (pure corpus data — headline, paper,
        # link — same trust class as the stats frame, nothing to review or
        # strip) and BEFORE validation, so its links are checked. The
        # literal narrative anchor intentionally skips digest/degraded
        # briefs, which carry their own READ THESE IN FULL section.
        from app.briefing.roundup import build_roundup

        roundup_md, roundup_urls = build_roundup(ranked, covered)
        if roundup_md and "\n## SOURCE HEALTH" in markdown:
            markdown = markdown.replace(
                "\n## SOURCE HEALTH", f"\n{roundup_md}\n## SOURCE HEALTH", 1
            )
            ctx.extra_citation_urls = roundup_urls
            from app.normalization import estimate_read_minutes

            words = len(markdown.split())
            minutes = estimate_read_minutes(words, settings.reading_words_per_minute)

        report = validate_brief(markdown, ctx, allow_synthetic=synthetic)
        _set_checkpoint(run_id, PipelineCheckpoint.VALIDATION_COMPLETE, session)

        # --- Persist clusters ---
        for bundle in bundles:
            cluster_row = db.StoryCluster(
                run_id=run_id,
                canonical_title=bundle.cluster.canonical_title[:512],
                event_summary=bundle.synthesis.what_happened,
                importance_score=bundle.score,
                signals_json=json.dumps(bundle.signals.model_dump()),
                synthesis_json=json.dumps(bundle.synthesis.model_dump(mode="json")),
                category=bundle.category,
            )
            session.add(cluster_row)
            session.flush()
            for art in bundle.cluster.articles:
                art_row = session.scalar(
                    select(db.Article).where(db.Article.content_hash == art.content_hash)
                )
                if art_row is not None:
                    relation = bundle.cluster.relations.get(art.url, "same_event")
                    session.add(
                        db.ClusterMembership(
                            cluster_id=cluster_row.id,
                            article_id=art_row.id,
                            similarity_score=bundle.cluster.similarities.get(art.url, 0.0),
                            relation=getattr(relation, "value", str(relation)),
                        )
                    )

        # --- Publication gate: representation and cluster purity ---
        # A healthy source that delivered almost nothing, or a covered
        # cluster that is still a theme-blob, makes the brief a draft — a
        # reviewer's problem, never a silent publish (AI review, 07-28).
        publish_blockers: list[str] = []
        if not synthetic:  # demo corpora are small by design
            if settings.publish_min_articles_per_source > 0:
                # Same-day corpus tiers (post-filter, so fresh and regen
                # agree): below min-1 blocks; exactly min-1 blocks unless
                # ingestion diagnostics verifiably resolved (then the
                # DEGRADED footer label discloses it); min+ is OK. A regen
                # judges the collection run's stored diagnostics, so the
                # same corpus cannot reach opposite verdicts.
                publish_blockers.extend(
                    _low_volume_blockers(
                        results,
                        corpus_counts,
                        _ingestion_diagnostics(outcome.factiva, briefing_date),
                        settings,
                    )
                )
            for bundle in bundles:
                if bundle.cluster.heterogeneous:
                    publish_blockers.append(
                        f"heterogeneous cluster covered: {bundle.cluster.canonical_title[:80]}"
                    )
            if settings.publish_min_articles_per_source > 0:
                # The same knob relaxes both representation gates (fixture
                # corpora set it to 0).
                publish_blockers.extend(_coverage_gaps(results, ranked, covered))
                publish_blockers.extend(
                    _representation_blockers(results, corpus_counts, covered_sources, settings)
                )
                publish_blockers.extend(_source_participation_blockers(results, settings))
        for blocker in publish_blockers:
            _record_event(session, run_id, "warning", "publication_gate", blocker[:490])
            outcome.messages.append(f"publication gate: {blocker}")

        # --- Write brief files (idempotent per date) ---
        if not report.ok or not review_publishable or publish_blockers:
            status = BriefingStatus.DRAFT_REVIEW_REQUIRED
        elif degraded:
            status = BriefingStatus.PUBLISHED_DEGRADED
        else:
            status = BriefingStatus.PUBLISHED
        out_dir = settings.resolve(settings.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        md_path = out_dir / f"dimon-brief-{briefing_date}.md"
        html_path = out_dir / f"dimon-brief-{briefing_date}.html"
        md_path.write_text(markdown, encoding="utf-8")
        html_path.write_text(
            render_html(markdown, title=f"Dimon Brief — {briefing_date}"), encoding="utf-8"
        )

        quality_lines = _quality_scorecard(
            session,
            run_id,
            settings,
            briefing_date=str(briefing_date),
            status=status.value,
            markdown=markdown,
            words=words,
            covered=len(covered),
            results=results,
            bundles=bundles,
            review_outcome=review_outcome,
        )

        # Persist the run's paper trail: selection, ranking, gates, and the
        # full editorial-review findings (which never appear in the brief).
        from app.briefing.run_report import render_run_report, write_run_report

        report_path = settings.resolve(settings.reports_dir) / f"dimon-run-{briefing_date}.md"
        write_run_report(
            report_path,
            render_run_report(
                briefing_date=str(briefing_date),
                status=status.value,
                words=words,
                read_minutes=minutes,
                articles_reviewed=len(all_articles),
                results=results,
                ranked=ranked,
                covered=covered,
                review=review_outcome,
                validation=report,
                publish_blockers=publish_blockers,
                factiva=outcome.factiva or None,
                degraded=degraded,
                degraded_reason=degraded_reason,
                corpus_counts=corpus_counts,
                # The fidelity section rides along after the scorecard.
                quality_lines=[*quality_lines, *fidelity_lines],
            ),
        )

        existing_brief = session.scalar(
            select(db.Briefing).where(db.Briefing.briefing_date == briefing_date)
        )
        if existing_brief is not None:
            brief_row = existing_brief
        else:
            brief_row = db.Briefing(briefing_date=briefing_date)
            session.add(brief_row)
        brief_row.title = f"Dimon Brief — {briefing_date}"
        brief_row.executive_summary = exec_summary
        brief_row.markdown_path = str(md_path)
        brief_row.html_path = str(html_path)
        brief_row.word_count = words
        brief_row.estimated_read_minutes = minutes
        brief_row.generated_at = datetime.now(UTC)
        brief_row.model = provider.model
        brief_row.status = status.value
        notes = report.errors + report.warnings
        if review_note:
            notes.append(review_note)
        brief_row.validation_notes = "\n".join(notes)[:2000]
        session.flush()

        run_row = session.get(db.CollectionRun, run_id)
        assert run_row is not None
        run_row.completed_at = datetime.now(UTC)
        run_row.article_count = len(all_articles)
        run_row.cluster_count = len(bundles)
        run_row.briefing_id = brief_row.id
        if (
            outcome.failed_sources
            or not report.ok
            or degraded
            or not review_publishable
            or publish_blockers
        ):
            run_row.status = RunStatus.COMPLETED_WITH_WARNINGS.value
            outcome.status = RunStatus.COMPLETED_WITH_WARNINGS
        else:
            run_row.status = RunStatus.COMPLETED.value
            outcome.status = RunStatus.COMPLETED
        run_row.error_summary = "; ".join(outcome.messages)[:1000]
        run_row.checkpoint = PipelineCheckpoint.PERSISTENCE_COMPLETE.value
        metrics: dict[str, object] = dict(provider.tracker.summary())
        metrics.update(
            {
                "provider": provider.name,
                "model": provider.model,
                "degraded": degraded,
                "resumed": resumed,
                "summary_batches_from_cache": summary_outcome.from_cache,
            }
        )
        if outcome.factiva:
            metrics["factiva"] = outcome.factiva
        run_row.llm_metrics_json = json.dumps(metrics, default=str)

        for msg in report.errors:
            _record_event(session, run_id, "error", "citation_validation", msg)

        outcome.briefing_id = brief_row.id
        outcome.briefing_status = status
        outcome.degraded = degraded
        outcome.checkpoint = PipelineCheckpoint.PERSISTENCE_COMPLETE.value
        outcome.usage = metrics

    logger.info(
        "run complete: %d articles, %d clusters, brief %s (%d words, ~%d min)",
        outcome.article_count,
        outcome.cluster_count,
        outcome.briefing_status.value if outcome.briefing_status else "?",
        words,
        minutes,
        extra={"stage": "complete", "run_id": run_id},
    )
    return outcome


def purge_expired_content(settings: Settings | None = None) -> int:
    """Delete expired temporary article text (DB rows and temp files)."""
    settings = settings or get_settings()
    now = datetime.now(UTC)
    removed = 0
    with session_scope() as session:
        expired = session.scalars(
            select(db.TemporaryArticleContent).where(db.TemporaryArticleContent.expires_at <= now)
        ).all()
        for row in expired:
            session.delete(row)
            removed += 1
    temp_dir = settings.resolve(settings.temp_dir)
    if temp_dir.exists():
        cutoff = now.timestamp() - settings.temp_article_retention_hours * 3600
        for f in temp_dir.iterdir():
            if f.is_file() and f.stat().st_mtime < cutoff:
                f.unlink(missing_ok=True)
                removed += 1
    logger.info("purged %d expired temporary items", removed)
    return removed


def check_auth_statuses() -> list[tuple[str, str]]:
    """Return (source, auth_status) pairs from the database."""
    with session_scope() as session:
        sources = session.scalars(select(db.Source).order_by(db.Source.name)).all()
        return [(s.name, s.auth_status) for s in sources]
