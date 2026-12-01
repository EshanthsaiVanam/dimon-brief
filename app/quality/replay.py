"""Replay harness: re-run WRITING + REVIEW over stored days before a prompt
or rule change ships, and compare scorecards with what those days produced.

For each of the last N dates with a stored run, the covered story material
(cluster syntheses, ranking signals, members, cached article summaries) is
rebuilt from the database, the CURRENT writer composes a fresh brief, the
CURRENT review loop (with deterministic grounding) corrects it, validation
runs, and the result is scored with the current thresholds.

Strictly read-only: one session that is rolled back and never committed, no
LLM cache reads or writes (every call is live — use ``--mock`` for a dry
run), no Briefing rows, brief files, run reports, scorecard history, alerts
or email. The only artifact is ``data/reports/replay-<timestamp>.md``.

What cannot be reconstructed exactly is listed in ``APPROXIMATIONS`` below,
which every report prints. Summaries prefer ArticleSummary rows, then the
article_summary cache; the stats header keeps the run's stored article count.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.briefing.composer import BriefContext, ClusterBundle, SourceHealth, compose_brief
from app.briefing.grounding import corpus_from_bundles, find_ungrounded
from app.briefing.review import run_editorial_review
from app.briefing.roundup import ROUNDUP_HEADING
from app.briefing.validator import validate_brief
from app.clustering.cluster import ClusterDraft
from app.config import Settings
from app.database import models as db
from app.database.engine import get_session_factory
from app.domain.enums import (
    ArticleType,
    AuthStatus,
    BriefingStatus,
    ClusterRelation,
    ErrorCategory,
    ExtractionStatus,
)
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    KeyFact,
    RankingSignals,
    RetrievedArticle,
)
from app.llm.base import LLMProvider, safe_error_label
from app.llm.cache import make_cache_key
from app.quality.scorecard import QualityThresholds, Scorecard, compute_scorecard, load_scorecard

logger = logging.getLogger(__name__)

_SOURCE_HEALTH = "\n## SOURCE HEALTH"
_LINK_URL = re.compile(r"\]\((https?://[^)\s]+)\)")
_ROUNDS_EVENT = re.compile(r"review loop: (\d+) correction round")

APPROXIMATIONS = (
    "Covered clusters = the run's stored clusters (rank order); degraded runs "
    "re-derive the covered count with the current budget and replay as the "
    "pipeline ran them (digest, no review).",
    "Member order is by similarity to the seed (not stored); the heterogeneous "
    "flag is not stored and taken as false.",
    "Summaries come from the article-summary cache (newest stored model/version).",
    "Source-health counts come from articles retrieved in the run window.",
    "The roundup is re-spliced from the stored brief; corpus publication gates "
    "are not re-run, so 'published' reflects validation + review only.",
    "No LLM cache is read or written: every call is live (or mock).",
    "The synthesis-fidelity step is NOT re-run: the stored syntheses already "
    "carry the removals the original run made, so a change to the fidelity "
    "rules is not exercised by a replay.",
)

# Each replayed day is a full live write + review: keep a replay bounded.
MAX_REPLAY_DAYS = 10


class ReplayRefused(Exception):
    """The replay must not run (too many days, or a production run is live).
    The message is safe to print."""


def check_replay_allowed(days: int) -> None:
    """Raise ReplayRefused unless a replay of ``days`` may start now."""
    if days > MAX_REPLAY_DAYS:
        raise ReplayRefused(
            f"--days is capped at {MAX_REPLAY_DAYS}; replay at most {MAX_REPLAY_DAYS} "
            f"stored dates per run (got {days})"
        )
    from app.scheduler.lock import inspect_run_lock

    lock = inspect_run_lock()
    if lock.active:
        raise ReplayRefused(
            f"a daily run is in progress (pid {lock.pid}); replay competes with it "
            "for the database and the Claude usage window — run it after the daily "
            "run finishes"
        )


def cost_note(provider: LLMProvider, settings: Settings, days: int) -> str:
    """What a live replay will spend, printed before it starts."""
    narrative = settings.brief_style == "narrative"
    review = settings.claude_enable_final_review
    rounds = max(0, settings.claude_review_max_rounds)
    writer = 1 if narrative else 0
    # Each review round is a review plus a correction, then a final review.
    reviewer = 1 + 2 * rounds if review else 0
    low = writer + (1 if review else 0)
    high = (writer + reviewer) * (2 if narrative and review else 1)
    plural = "day" if days == 1 else "days"
    return (
        f"Cost note: a live replay of up to {days} {plural} with {provider.name} makes "
        f"every model call uncached — about {low * days}-{high * days} call(s) "
        f"(writer {provider.model_for('brief_composition')}, reviewer "
        f"{provider.model_for('editorial_review')}), counted against your usage. "
        "Use --mock for a free dry run."
    )


def thresholds_from_settings(settings: Settings) -> QualityThresholds:
    return QualityThresholds(
        min_words=settings.quality_min_words,
        max_words=settings.quality_max_words,
        min_stories=settings.quality_min_stories,
        max_stories=settings.quality_max_stories,
        min_citations_per_source=settings.quality_min_citations_per_source,
        max_review_rounds=settings.quality_max_review_rounds,
    )


@contextmanager
def read_only_session() -> Iterator[Session]:
    """A session that is always rolled back: nothing it touches persists."""
    session = get_session_factory()()
    try:
        yield session
    finally:
        session.rollback()
        session.close()


@dataclass(frozen=True)
class ReconstructedDay:
    briefing_date: str
    run_id: int
    ctx: BriefContext
    bundles: list[ClusterBundle]
    allow_synthetic: bool
    delivering_sources: list[str]
    stories_covered: int
    original_markdown: str | None = None
    original_status: str = ""
    original_review_rounds: int = 0
    original_duration: float | None = None
    degraded_original: bool = False


@dataclass(frozen=True)
class DayComparison:
    briefing_date: str
    run_id: int
    before: Scorecard | None = None
    after: Scorecard | None = None
    baseline_source: str = ""
    error: str = ""
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class ReplayRun:
    path: Path
    text: str
    comparisons: list[DayComparison]


def find_replay_runs(session: Session, days: int) -> list[tuple[str, int]]:
    """(date, run_id) for the newest ``days`` dates that stored clusters —
    the latest such run per date — newest first."""
    rows = session.execute(
        select(db.CollectionRun.run_date, func.max(db.CollectionRun.id))
        .join(db.StoryCluster, db.StoryCluster.run_id == db.CollectionRun.id)
        .group_by(db.CollectionRun.run_date)
        .order_by(db.CollectionRun.run_date.desc())
        .limit(max(0, days))
    ).all()
    return [(str(day), int(run_id)) for day, run_id in rows]


# --- reconstruction -------------------------------------------------------


def _enum[E: StrEnum](enum_cls: type[E], value: str, default: E) -> E:
    try:
        return enum_cls(value)
    except ValueError:
        return default


def _error_category(value: str) -> ErrorCategory | None:
    try:
        return ErrorCategory(value) if value else None
    except ValueError:
        return None


def _summary_versions(session: Session) -> list[tuple[str, str]]:
    rows = session.execute(
        select(db.LLMCacheEntry.model, db.LLMCacheEntry.prompt_version)
        .where(db.LLMCacheEntry.task_type == "article_summary")
        .distinct()
    ).all()
    return [(str(model), str(version)) for model, version in rows]


def _summary_from_row(row: db.ArticleSummary) -> ArticleSummaryModel:
    def loads(raw: str) -> list[object]:
        try:
            value = json.loads(raw or "[]")
        except ValueError:
            return []
        return value if isinstance(value, list) else []

    facts = [
        KeyFact(fact=item) if isinstance(item, str) else KeyFact.model_validate(item)
        for item in loads(row.key_facts_json)
    ]
    return ArticleSummaryModel(
        one_sentence_summary=row.summary,
        key_facts=facts,
        entities=[str(e) for e in loads(row.entities_json)],
        uncertainties=[row.uncertainty_notes] if row.uncertainty_notes else [],
    )


def _load_summary(
    session: Session, article: db.Article, versions: list[tuple[str, str]]
) -> ArticleSummaryModel | None:
    """Read-only cache lookup (``cache_get`` would delete drifted entries)."""
    if article.summary is not None:
        return _summary_from_row(article.summary)
    best: tuple[datetime | None, ArticleSummaryModel] | None = None
    for model, version in versions:
        key = make_cache_key(article.content_hash, "article_summary", model, version)
        entry = session.get(db.LLMCacheEntry, key)
        if entry is None:
            continue
        try:
            parsed = ArticleSummaryModel.model_validate_json(entry.response_json)
        except ValueError:
            continue
        newer = best is None or (
            entry.created_at is not None and (best[0] is None or entry.created_at > best[0])
        )
        if newer:
            best = (entry.created_at, parsed)
    return best[1] if best else None


def _retrieved(row: db.Article) -> RetrievedArticle:
    return RetrievedArticle(
        source_name=row.source.name,
        headline=row.headline,
        url=row.url or row.canonical_url,
        canonical_url=row.canonical_url,
        section=row.section,
        byline=row.byline,
        published_at=row.published_at,
        updated_at=row.updated_at,
        article_type=_enum(ArticleType, row.article_type, ArticleType.REPORTING),
        prominence_score=row.prominence_score,
        discovery_method=row.discovery_method or "database",
        word_count=row.word_count,
        content_hash=row.content_hash,
        extraction_status=_enum(
            ExtractionStatus, row.extraction_status, ExtractionStatus.EXTRACTED
        ),
    )


def _bundle(
    session: Session, row: db.StoryCluster, versions: list[tuple[str, str]]
) -> ClusterBundle:
    members = sorted(row.memberships, key=lambda m: (-m.similarity_score, m.article_id))
    cluster = ClusterDraft()
    summaries: dict[str, ArticleSummaryModel] = {}
    for member in members:
        article = _retrieved(member.article)
        cluster.articles.append(article)
        cluster.relations[article.url] = _enum(
            ClusterRelation, member.relation, ClusterRelation.SAME_EVENT
        )
        cluster.similarities[article.url] = member.similarity_score
        summary = _load_summary(session, member.article, versions)
        if summary is not None:
            summaries[article.url] = summary
    if not cluster.articles:
        raise ValueError(f"cluster {row.id} has no stored members")
    return ClusterBundle(
        cluster=cluster,
        synthesis=ClusterSynthesisModel.model_validate_json(row.synthesis_json),
        signals=RankingSignals.model_validate_json(row.signals_json or "{}"),
        score=row.importance_score,
        summaries=summaries,
    )


def _covered(bundles: list[ClusterBundle], degraded: bool, settings: Settings) -> list[int]:
    if not degraded:
        return list(range(len(bundles)))
    from app.ranking.scorer import covered_cluster_indices

    ranked = [(b.cluster, b.signals, b.score) for b in bundles]
    return sorted(
        covered_cluster_indices(
            ranked,
            max(1, settings.brief_max_story_clusters),
            settings.brief_min_clusters_per_source,
        )
    )


def _naive_utc(moment: datetime | None) -> datetime | None:
    """SQLite hands back naive UTC; normalize aware values to match."""
    if moment is None or moment.tzinfo is None:
        return moment
    return moment.astimezone(UTC).replace(tzinfo=None)


def _window_counts(session: Session, run: db.CollectionRun) -> dict[str, int]:
    start = _naive_utc(run.started_at)
    if start is None:
        return {}
    end = _naive_utc(run.completed_at) or start + timedelta(hours=6)
    rows = session.execute(
        select(db.Source.name, func.count(db.Article.id))
        .join(db.Article, db.Article.source_id == db.Source.id)
        .where(db.Article.retrieved_at >= start, db.Article.retrieved_at <= end)
        .group_by(db.Source.name)
    ).all()
    return {str(name): int(count) for name, count in rows}


def _source_health(
    session: Session, run: db.CollectionRun, bundles: list[ClusterBundle], settings: Settings
) -> list[SourceHealth]:
    sources = {s.name: s for s in session.scalars(select(db.Source))}
    failed: dict[str, str] = {}
    events = session.scalars(
        select(db.RunEvent)
        .where(db.RunEvent.run_id == run.id, db.RunEvent.severity == "warning")
        .order_by(db.RunEvent.id)
    )
    for event in events:
        if event.component in sources:
            failed.setdefault(event.component, event.safe_message)
    members: dict[str, set[str]] = {}
    for b in bundles:
        for a in b.cluster.articles:
            members.setdefault(a.source_name, set()).add(a.url)
    counts = _window_counts(session, run)
    health: list[SourceHealth] = []
    for name in sorted((set(counts) | set(members)) - set(failed)):
        reviewed = counts.get(name) or len(members.get(name, ()))
        health.append(
            SourceHealth(
                source_name=name,
                ok=True,
                auth_status=AuthStatus.NOT_APPLICABLE,
                reviewed_count=reviewed,
                collected_count=reviewed,
                represented_in_covered=name in members,
                low_volume=0 < reviewed < settings.publish_min_articles_per_source,
            )
        )
    for name, message in sorted(failed.items()):
        row = sources[name]
        health.append(
            SourceHealth(
                source_name=name,
                ok=False,
                auth_status=_enum(AuthStatus, row.auth_status, AuthStatus.UNKNOWN),
                reviewed_count=0,
                error_category=_error_category(row.last_error_code),
                safe_message=message,
                represented_in_covered=False,
            )
        )
    return health


def _original_brief(session: Session, run: db.CollectionRun) -> tuple[str | None, str]:
    if run.briefing_id is None:
        return None, ""
    brief = session.get(db.Briefing, run.briefing_id)
    if brief is None or brief.briefing_date != run.run_date:
        return None, ""
    path = Path(brief.markdown_path) if brief.markdown_path else None
    try:
        text = path.read_text(encoding="utf-8") if path and path.is_file() else None
    except OSError:
        text = None
    return text, brief.status


def _degraded_reason(session: Session, run_id: int) -> str:
    message = session.scalar(
        select(db.RunEvent.safe_message)
        .where(db.RunEvent.run_id == run_id, db.RunEvent.component == "llm")
        .where(db.RunEvent.safe_message.like("degraded mode:%"))
        .order_by(db.RunEvent.id)
    )
    return (message or "").removeprefix("degraded mode:").strip()[:200]


def _original_rounds(session: Session, run_id: int) -> int:
    rounds = 0
    for message in session.scalars(
        select(db.RunEvent.safe_message)
        .where(db.RunEvent.run_id == run_id, db.RunEvent.component == "editorial_review")
        .order_by(db.RunEvent.id)
    ):
        match = _ROUNDS_EVENT.search(message)
        if match:
            rounds = int(match.group(1))
    return rounds


def reconstruct_day(session: Session, run_id: int, settings: Settings) -> ReconstructedDay:
    """Rebuild the writer's input for one stored run. Raises on bad data."""
    from app.brief_regen import is_synthetic_article
    from app.pipeline import _previous_brief_titles

    run = session.get(db.CollectionRun, run_id)
    if run is None:
        raise ValueError(f"run {run_id} not found")
    rows = session.scalars(
        select(db.StoryCluster).where(db.StoryCluster.run_id == run_id).order_by(db.StoryCluster.id)
    ).all()
    versions = _summary_versions(session)
    stored = [_bundle(session, row, versions) for row in rows]
    try:
        metrics = json.loads(run.llm_metrics_json or "{}")
    except ValueError:
        metrics = {}
    degraded = bool(isinstance(metrics, dict) and metrics.get("degraded"))
    # Non-degraded runs stored exactly the covered clusters; a degraded run
    # stored every ranked one and the pipeline handed them ALL to the
    # composer (which slices to the budget) — mirror both.
    covered = _covered(stored, degraded, settings)
    if not covered:
        raise ValueError(f"run {run_id} has no covered clusters")
    health = _source_health(session, run, [stored[i] for i in covered], settings)
    tz = ZoneInfo(settings.app_timezone)
    ctx = BriefContext(
        briefing_date=datetime.strptime(run.run_date, "%Y-%m-%d").replace(tzinfo=tz),
        bundles=stored,
        source_health=health,
        articles_reviewed=run.article_count or sum(h.reviewed_count for h in health),
        previous_titles=_previous_brief_titles(session, run.run_date),
        words_per_minute=settings.reading_words_per_minute,
        target_min_words=settings.brief_target_min_words,
        target_max_words=settings.brief_target_max_words,
        max_story_clusters=max(settings.brief_max_story_clusters, len(covered)),
        clusters_identified=len(stored),
        degraded=degraded,
        degraded_reason=_degraded_reason(session, run_id) if degraded else "",
    )
    markdown, status = _original_brief(session, run)
    started, completed = _naive_utc(run.started_at), _naive_utc(run.completed_at)
    duration = (completed - started).total_seconds() if started and completed else None
    urls = [a.canonical_url or a.url for b in stored for a in b.cluster.articles]
    return ReconstructedDay(
        briefing_date=run.run_date,
        run_id=run_id,
        ctx=ctx,
        bundles=stored,
        allow_synthetic=bool(urls) and all(is_synthetic_article(u) for u in urls),
        delivering_sources=sorted(h.source_name for h in health if h.ok and h.reviewed_count),
        stories_covered=len(covered),
        original_markdown=markdown,
        original_status=status,
        original_review_rounds=_original_rounds(session, run_id),
        original_duration=duration,
        degraded_original=degraded,
    )


# --- replay ---------------------------------------------------------------


def _url_sources(bundles: list[ClusterBundle]) -> dict[str, str]:
    out: dict[str, str] = {}
    for bundle in bundles:
        for article in bundle.cluster.articles:
            for url in (article.url, article.canonical_url):
                if url:
                    out[url] = article.source_name
    return out


def _score(
    day: ReconstructedDay,
    settings: Settings,
    *,
    status: str,
    markdown: str,
    review_rounds: int,
    duration: float | None,
) -> Scorecard:
    return compute_scorecard(
        briefing_date=day.briefing_date,
        status=status,
        markdown=markdown,
        words=len(markdown.split()),
        stories_covered=day.stories_covered,
        sources=day.delivering_sources,
        url_sources=_url_sources(day.bundles),
        review_rounds=review_rounds,
        grounding_flags=len(find_ungrounded(markdown, corpus_from_bundles(day.bundles))),
        duration_seconds=duration,
        thresholds=thresholds_from_settings(settings),
    )


def baseline_for(day: ReconstructedDay, settings: Settings) -> tuple[Scorecard | None, str]:
    """The day's saved scorecard, else one recomputed from its stored brief."""
    saved = load_scorecard(settings.resolve(settings.reports_dir), day.briefing_date)
    if saved is not None:
        return saved, "saved scorecard"
    if not day.original_markdown:
        return None, "no baseline (no saved scorecard or stored brief)"
    card = _score(
        day,
        settings,
        status=day.original_status or "UNKNOWN",
        markdown=day.original_markdown,
        review_rounds=day.original_review_rounds,
        duration=day.original_duration,
    )
    return card, "recomputed from stored brief"


def _original_roundup(markdown: str | None) -> str:
    if not markdown:
        return ""
    start = markdown.find(ROUNDUP_HEADING)
    end = markdown.find(_SOURCE_HEALTH, start) if start != -1 else -1
    return markdown[start:end] if end != -1 else ""


def _with_roundup(markdown: str, day: ReconstructedDay) -> tuple[str, BriefContext]:
    section = _original_roundup(day.original_markdown)
    if not section or _SOURCE_HEALTH not in markdown:
        return markdown, day.ctx
    spliced = markdown.replace(_SOURCE_HEALTH, f"\n{section}{_SOURCE_HEALTH}", 1)
    return spliced, replace(day.ctx, extra_citation_urls=set(_LINK_URL.findall(section)))


async def _compose(
    ctx: BriefContext,
    provider: LLMProvider,
    narrative: bool,
    revision_notes: list[str],
    notes: list[str],
) -> str:
    """The pipeline's compose_once, without the cache (session=None)."""
    if not narrative:
        return compose_brief(ctx)[0]
    from app.briefing.narrative import compose_narrative_brief

    try:
        markdown, _, _, _ = await compose_narrative_brief(
            ctx, provider, None, revision_notes=revision_notes
        )
        return markdown
    except Exception as exc:
        notes.append(f"narrative composition failed ({safe_error_label(exc)}); digest used")
        return compose_brief(ctx)[0]


async def replay_day(
    day: ReconstructedDay, provider: LLMProvider, settings: Settings
) -> tuple[Scorecard, list[str]]:
    """Compose -> review (one recomposition on outright rejection) -> roundup
    -> validate -> score, mirroring app/pipeline.py's run_daily. A degraded
    original replays as it ran: deterministic digest, no review."""
    notes: list[str] = []
    ctx = day.ctx
    degraded = day.degraded_original
    narrative = settings.brief_style == "narrative" and not degraded
    corpus = corpus_from_bundles(day.bundles)
    review = None
    publishable = True
    revision_notes: list[str] = []
    for attempt in range(2):
        markdown = await _compose(ctx, provider, narrative, revision_notes, notes)
        if not settings.claude_enable_final_review or degraded:
            break
        review = await run_editorial_review(
            markdown,
            day.bundles,
            provider,
            validator=lambda md: validate_brief(md, ctx, allow_synthetic=day.allow_synthetic),
            session=None,
            max_rounds=max(0, settings.claude_review_max_rounds),
            grounding=lambda md: find_ungrounded(md, corpus),
        )
        markdown, publishable = review.markdown, review.publishable
        if review.skipped_reason:
            notes.append(f"review: {review.skipped_reason}")
        findings = review.findings
        if publishable or not narrative or attempt > 0 or not findings:
            break
        if not findings.required_corrections:
            break
        revision_notes = findings.required_corrections[:8]
        notes.append(f"recomposed under {len(revision_notes)} reviewer correction(s)")
    markdown, final_ctx = _with_roundup(markdown, day)
    report = validate_brief(markdown, final_ctx, allow_synthetic=day.allow_synthetic)
    if not report.ok:
        notes.append(f"validation: {len(report.errors)} error(s)")
    if not (report.ok and publishable):
        status = BriefingStatus.DRAFT_REVIEW_REQUIRED
    elif degraded:
        status = BriefingStatus.PUBLISHED_DEGRADED
    else:
        status = BriefingStatus.PUBLISHED
    card = _score(
        day,
        settings,
        status=status.value,
        markdown=markdown,
        review_rounds=review.rounds if review is not None else 0,
        duration=None,
    )
    return card, notes


# --- report ---------------------------------------------------------------


def _pair(before: object, after: object) -> str:
    return f"{before} → {after}"


def _cites(card: Scorecard | None) -> dict[str, int]:
    return card.citations_per_source if card else {}


def _row(c: DayComparison) -> str:
    b, a = c.before, c.after
    if a is None:
        return f"| {c.briefing_date} | skipped | | | | | |"

    def val(card: Scorecard | None, attr: str) -> str:
        return str(getattr(card, attr)) if card is not None else "n/a"

    papers = sorted(set(_cites(b)) | set(_cites(a)))
    cites = ", ".join(
        f"{p} {_cites(b).get(p, 0) if b else 'n/a'}→{_cites(a).get(p, 0)}" for p in papers
    )
    published = _pair(
        ("yes" if b.published else "no") if b else "n/a", "yes" if a.published else "no"
    )
    cells = [
        c.briefing_date,
        _pair(val(b, "words"), a.words),
        _pair(val(b, "stories_covered"), a.stories_covered),
        cites or "none",
        _pair(val(b, "review_rounds"), a.review_rounds),
        _pair(val(b, "grounding_flags"), a.grounding_flags),
        published,
    ]
    return "| " + " | ".join(cells) + " |"


def _mean(values: list[int]) -> str:
    return f"{sum(values) / len(values):,.0f}" if values else "n/a"


def summary_line(comparisons: list[DayComparison]) -> str:
    done = [c for c in comparisons if c.after is not None]
    skipped = len(comparisons) - len(done)
    head = f"Summary: {len(done)} replayed, {skipped} skipped"
    if not done:
        return head + "."
    paired = [c for c in done if c.before is not None]
    if not paired:
        return head + "; no day had a baseline to compare against."
    before = [c.before for c in paired if c.before is not None]
    after_paired = [c.after for c in paired if c.after is not None]
    parts = [
        head,
        f"published {sum(x.published for x in before)}/{len(before)} → "
        f"{sum(x.published for x in after_paired)}/{len(after_paired)}",
        f"mean words {_mean([x.words for x in before])} → {_mean([x.words for x in after_paired])}",
        f"total review rounds {sum(x.review_rounds for x in before)} → "
        f"{sum(x.review_rounds for x in after_paired)}",
        f"ungrounded {sum(x.grounding_flags for x in before)} → "
        f"{sum(x.grounding_flags for x in after_paired)}",
        f"threshold breaches {sum(len(x.breaches) for x in before)} → "
        f"{sum(len(x.breaches) for x in after_paired)}",
    ]
    return "; ".join(parts) + " (before/after totals over days with a baseline)."


def render_replay_report(
    comparisons: list[DayComparison],
    *,
    provider: LLMProvider,
    settings: Settings,
    days: int,
    generated_at: datetime,
) -> str:
    review = (
        f"on, max {settings.claude_review_max_rounds} round(s)"
        if settings.claude_enable_final_review
        else "off"
    )
    lines = [
        f"# Replay report — {generated_at:%Y-%m-%d %H:%M}",
        "",
        f"- Provider: {provider.name} (writer {provider.model_for('brief_composition')}, "
        f"reviewer {provider.model_for('editorial_review')})",
        f"- Brief style: {settings.brief_style}; review: {review}",
        f"- Dates requested: the newest {days} stored date(s) with story clusters",
        "",
    ]
    if not comparisons:
        lines += [f"No stored runs with story clusters (newest {days} date(s) checked).", ""]
    else:
        lines += [
            "Before = what the day produced; after = the current writer + review "
            "loop over the same stored story material.",
            "",
            "| Date | Words | Stories | Citations per paper | Review rounds "
            "| Ungrounded | Published |",
            "|---|---|---|---|---|---|---|",
            *(_row(c) for c in comparisons),
            "",
            "## Per-day notes",
            "",
        ]
        for c in comparisons:
            if c.after is None:
                lines.append(f"- {c.briefing_date}: SKIPPED — {c.error}")
                continue
            breaches = "; ".join(c.after.breaches) or "none"
            extra = f"; {'; '.join(c.notes)}" if c.notes else ""
            lines.append(
                f"- {c.briefing_date} (run {c.run_id}): baseline {c.baseline_source}; "
                f"after status {c.after.status}; after breaches: {breaches}{extra}"
            )
        lines.append("")
    lines += ["## Approximations", "", *(f"- {a}" for a in APPROXIMATIONS), ""]
    lines += [summary_line(comparisons), ""]
    return "\n".join(lines)


def _report_path(reports_dir: Path, stamp: datetime) -> Path:
    base = f"replay-{stamp:%Y%m%d-%H%M%S}"
    path = reports_dir / f"{base}.md"
    n = 2
    while path.exists():
        path = reports_dir / f"{base}-{n}.md"
        n += 1
    return path


async def _replay_one(
    day: ReconstructedDay, provider: LLMProvider, settings: Settings
) -> DayComparison:
    notes = ["original run was degraded: digest, no review"] if day.degraded_original else []
    try:
        before, source = baseline_for(day, settings)
    except Exception as exc:
        before, source = None, f"no baseline (failed: {safe_error_label(exc)})"
    try:
        after, replay_notes = await replay_day(day, provider, settings)
    except Exception as exc:
        logger.warning("replay of %s failed: %s", day.briefing_date, safe_error_label(exc))
        return DayComparison(
            day.briefing_date,
            day.run_id,
            before=before,
            baseline_source=source,
            error=f"replay failed ({safe_error_label(exc)})",
        )
    return DayComparison(
        day.briefing_date,
        day.run_id,
        before=before,
        after=after,
        baseline_source=source,
        notes=notes + replay_notes,
    )


async def run_replay(settings: Settings, provider: LLMProvider, days: int = 5) -> ReplayRun:
    """Replay the newest ``days`` stored dates; write and return the report.

    Raises ReplayRefused (before reading anything) when ``days`` exceeds
    MAX_REPLAY_DAYS or a production run holds the run lock.
    """
    check_replay_allowed(days)
    comparisons: list[DayComparison] = []
    reconstructed: list[ReconstructedDay] = []
    with read_only_session() as session:
        for run_date, run_id in find_replay_runs(session, days):
            try:
                reconstructed.append(reconstruct_day(session, run_id, settings))
            except Exception as exc:
                label = safe_error_label(exc)
                logger.warning("could not reconstruct %s: %s", run_date, label)
                comparisons.append(
                    DayComparison(run_date, run_id, error=f"reconstruction failed ({label})")
                )
    for day in reconstructed:
        comparisons.append(await _replay_one(day, provider, settings))
    comparisons.sort(key=lambda c: c.briefing_date, reverse=True)

    now = datetime.now(ZoneInfo(settings.app_timezone))
    text = render_replay_report(
        comparisons, provider=provider, settings=settings, days=days, generated_at=now
    )
    reports_dir = settings.resolve(settings.reports_dir)
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = _report_path(reports_dir, now)
    path.write_text(text, encoding="utf-8")
    return ReplayRun(path=path, text=text, comparisons=comparisons)
