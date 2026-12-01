"""Single-article brief composition.

The user reads one cohesive piece — the day's stories woven into a narrative
with takeaways — rather than a sectioned digest. The article prose is the
one part an LLM writes at document level, and it is fenced in on both sides:
the prompt forbids outside facts and restricts links to each story's known
citations, and downstream citation validation still gates publishing. The
stats header, takeaways rendering, and source-health footer stay
deterministic, so honesty disclosures never depend on the model.

The sectioned composer (``composer.compose_brief``) remains the fallback for
degraded mode and for any composition failure.
"""

from __future__ import annotations

import hashlib
import logging
import re
import weakref
from collections import Counter
from dataclasses import dataclass

from sqlalchemy.orm import Session

from app.briefing.composer import (
    BriefContext,
    ClusterBundle,
    _citation_links,
    _sixty_second_brief,
    _source_health_section,
    display_source,
    mode_note_lines,
)
from app.config import get_settings
from app.domain.models import NarrativeBriefModel
from app.llm.base import LLMProvider
from app.llm.cache import cache_get, cache_put, make_cache_key
from app.normalization import estimate_read_minutes, normalize_url, word_count
from app.summarization.batch import route_and_date
from app.summarization.prompts import (
    NARRATIVE_BRIEF_PROMPT,
    NARRATIVE_BRIEF_SYSTEM,
    NARRATIVE_BRIEF_VERSION,
    NARRATIVE_LENGTH_RETRY,
    NARRATIVE_STORY_BLOCK,
)

logger = logging.getLogger(__name__)

# The article body's budget is the brief target minus everything around it.
# A flat 300-word allowance under-counted that frame, and with the writer
# also running past its own range the 2026-10-01 brief published at 4,327
# words (body 3,939 + takeaways 186 + roundup 129 + SOURCE HEALTH 46 +
# header 27). The deterministic frame is now measured; only the parts
# written later are reserved:
# - takeaways: up to five one-sentence items (live 152-191 words);
_TAKEAWAYS_WORD_RESERVE = 190
# - the "ALSO ON THE FRONT AND BUSINESS PAGES" roundup, appended by the
#   pipeline after review (up to 8 lines; live 114-129 words);
_ROUNDUP_WORD_RESERVE = 130
# - the "## <title>" line, unknown until the model writes it;
_TITLE_WORD_RESERVE = 15
# - the reading-time line inserted after assembly.
_READING_TIME_WORDS = 5  # "Estimated reading time: N minutes"
# The writer is aimed at the MIDDLE of the brief's band, never its edges: a
# model asked for 2,700-3,500 words wrote 3,939. Half-width of its range.
_BODY_RANGE_HALF_WIDTH = 150
_MIN_BODY_WORDS = 800
_LINK_RE = re.compile(r"\]\((https?://[^)\s]+)\)")
# A length retry may thin a publication's citations, but never below two
# (the scorecard's per-source floor) unless the draft itself had fewer.
_MIN_CITATIONS_KEPT = 2
# The shared retry prompt asks for one citation per publication; the guard
# needs two, so the writer is told the stricter rule it will be held to.
_RETRY_CITATION_RULE = (
    "\nKeep at least two citations for every publication the draft cites two or more times."
)
_LENGTH_RETRY_TASK = "narrative_length_retry"
# Runs (BriefContext objects, by id) whose length retry already failed: the
# pipeline may compose twice per run, and a failed retry (usage limit,
# timeout) is not spent again in the recomposition round.
_FAILED_RETRY_RUNS: set[int] = set()


@dataclass(frozen=True)
class WordBand:
    """The published brief's word band: the configured target narrowed to
    the band the quality scorecard checks."""

    min_words: int
    max_words: int


@dataclass(frozen=True)
class BodyTarget:
    """Word targets for the model-written article body."""

    min_words: int
    max_words: int
    ceiling: int


def length_band(
    ctx: BriefContext, quality_min: int | None = None, quality_max: int | None = None
) -> WordBand:
    """Intersect the brief target with the scorecard's quality band.

    Aiming at the middle of the target alone (3,000-3,800 -> 3,400) left a
    +/-150 range plus a roundup reserve that is unused on roundup-less days
    straddling the scorecard's 3,200 floor. Unset limits come from settings.
    """
    if quality_min is None or quality_max is None:
        settings = get_settings()
        quality_min = settings.quality_min_words if quality_min is None else quality_min
        quality_max = settings.quality_max_words if quality_max is None else quality_max
    high = min(ctx.target_max_words, quality_max)
    # A quality floor above the brief's own ceiling (a scaled-down RSS
    # target under the full-text scorecard) cannot apply; keep the target.
    floor = quality_min if quality_min <= high else ctx.target_min_words
    low = min(max(ctx.target_min_words, floor), high)
    return WordBand(min_words=low, max_words=high)


def frame_words(ctx: BriefContext) -> int:
    """Words the published brief carries outside the article body: the real
    deterministic frame, measured, plus reserves for parts written later."""
    empty = NarrativeBriefModel(title="", article_markdown="", takeaways=[])
    return (
        word_count(assemble_narrative(ctx, empty))
        + _READING_TIME_WORDS
        + _TITLE_WORD_RESERVE
        + _TAKEAWAYS_WORD_RESERVE
        + _ROUNDUP_WORD_RESERVE
    )


def body_target(ctx: BriefContext, frame: int, band: WordBand | None = None) -> BodyTarget:
    """Aim the body at the middle of the brief's band; cap it at the top."""
    band = band or length_band(ctx)
    ceiling = max(_MIN_BODY_WORDS + 200, band.max_words - frame)
    aim = (band.min_words + band.max_words) // 2 - frame
    low = max(_MIN_BODY_WORDS, aim - _BODY_RANGE_HALF_WIDTH)
    high = min(ceiling, max(low + 200, aim + _BODY_RANGE_HALF_WIDTH))
    return BodyTarget(min_words=min(low, high), max_words=high, ceiling=ceiling)


def expected_total_words(assembled: str) -> int:
    """Published length of an assembled brief: its words now, plus the
    reading-time line and the roundup the pipeline appends afterwards."""
    return word_count(assembled) + _READING_TIME_WORDS + _ROUNDUP_WORD_RESERVE


def cited_counts(markdown: str, url_sources: dict[str, str]) -> Counter[str]:
    """Citations per publication, by known article URL. Links are compared
    normalized (as the citation validator does), so a trailing-slash or
    www. variant still counts; ``url_sources`` keys are already normalized."""
    counts: Counter[str] = Counter()
    for url in _LINK_RE.findall(markdown):
        source = url_sources.get(normalize_url(url))
        if source is not None:
            counts[source] += 1
    return counts


def cited_sources(markdown: str, url_sources: dict[str, str]) -> set[str]:
    """Publications the markdown cites, by their known article URLs."""
    return set(cited_counts(markdown, url_sources))


def _url_sources(bundles: list[ClusterBundle]) -> dict[str, str]:
    """Normalized article URL -> publication. Normalization keeps content
    query parameters, so distinct Factiva documents (accessionno) stay apart."""
    out: dict[str, str] = {}
    for bundle in bundles:
        for art in bundle.cluster.articles:
            for url in (art.url, art.canonical_url):
                if url:
                    out[normalize_url(url)] = art.source_name
    return out


def _thinned_sources(before: Counter[str], after: Counter[str]) -> list[str]:
    """Publications whose citations fell below min(2, their draft count)."""
    return sorted(
        source
        for source, count in before.items()
        if after.get(source, 0) < min(_MIN_CITATIONS_KEPT, count)
    )


def _story_block(rank: int, bundle: ClusterBundle) -> str:
    syn = bundle.synthesis
    extras = []
    if syn.whats_new:
        extras.append(f"WHAT'S NEW: {syn.whats_new.strip()}")
    framing = " ".join(x for x in (syn.emphasis_differences, syn.framing_differences) if x)
    if framing:
        extras.append(f"FRAMING: {framing.strip()}")
    if syn.unique_facts:
        extras.append("UNIQUELY REPORTED: " + " ".join(syn.unique_facts[:3]))
    if syn.uncertainties:
        extras.append(f"UNCERTAIN: {syn.uncertainties.strip()}")
    covered = ", ".join(display_source(s) for s in sorted(bundle.cluster.sources))
    extras.append(f"COVERED BY: {covered}")
    # Session context per article: print editions report the previous
    # session's close; live sources may be intraday. Without this the
    # composer cannot know two sets of market figures describe different days.
    dated = []
    for art in bundle.cluster.articles[:6]:
        dated.append(f"{display_source(art.source_name)} ({route_and_date(art)})")
    extras.append("SOURCE DATES: " + "; ".join(dated))
    # Event dates, when the summaries state them: the writer must lead with
    # the newest development, not replay an old event as today's news
    # (review #7: a January conviction ran as Monday's news).
    events = []
    for art in bundle.cluster.articles[:6]:
        summary = bundle.summaries.get(art.url)
        if summary is not None and summary.event_date:
            events.append(f"{display_source(art.source_name)}: {summary.event_date}")
    if events:
        extras.append("EVENT DATES: " + "; ".join(events))
    if bundle.cluster.heterogeneous:
        extras.append(
            "CAUTION: this cluster groups loosely related items — treat each "
            "as a separate story; do not merge their facts or entities."
        )
    extras_text = "\n".join(extras) + "\n" if extras else ""
    return NARRATIVE_STORY_BLOCK.format(
        rank=rank,
        headline=syn.neutral_headline,
        what_happened=syn.what_happened.strip(),
        why_it_matters=syn.why_it_matters.strip(),
        extras=extras_text,
        citations=_citation_links(bundle) or "(none available)",
    )


def build_narrative_prompt(
    ctx: BriefContext, bundles: list[ClusterBundle], band: WordBand | None = None
) -> str:
    stories = "\n".join(_story_block(i + 1, b) for i, b in enumerate(bundles))
    target = body_target(ctx, frame_words(ctx), band)
    return NARRATIVE_BRIEF_PROMPT.format(
        date=ctx.briefing_date.strftime("%A, %B %d, %Y"),
        min_words=target.min_words,
        max_words=target.max_words,
        ceiling=target.ceiling,
        stories=stories,
    )


def assemble_narrative(ctx: BriefContext, piece: NarrativeBriefModel) -> str:
    """Wrap the model's article in the deterministic frame."""
    bundles = ctx.bundles[: max(1, ctx.max_story_clusters)]
    ok_sources = [h for h in ctx.source_health if h.ok]
    date_str = ctx.briefing_date.strftime("%A, %B %d, %Y")
    parts = [
        "# DIMON BRIEF",
        f"## {date_str}",
        "",
        f"Sources successfully processed: {len(ok_sources)}/{len(ctx.source_health)}  ",
        f"Articles reviewed: {ctx.articles_reviewed}  ",
        f"Story clusters: {len(bundles)} covered, "
        f"of {ctx.clusters_identified or len(ctx.bundles)} identified",
        *mode_note_lines(ctx),
        "",
        f"## {piece.title.strip()}",
        "",
        piece.article_markdown.strip(),
        "",
    ]
    if piece.takeaways:
        parts += [
            "## TAKEAWAYS",
            "",
            "\n".join(f"- {t.strip()}" for t in piece.takeaways[:5] if t.strip()),
            "",
        ]
    parts += [
        "## SOURCE HEALTH",
        "",
        _source_health_section(ctx.source_health),
        "",
    ]
    return "\n".join(parts)


async def _write(
    provider: LLMProvider,
    prompt: str,
    model: str,
    session: Session | None,
    task_type: str = "narrative_brief",
) -> NarrativeBriefModel:
    """One structured writer call, cached on the prompt's content."""
    cache_key = make_cache_key(
        hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        task_type,
        model,
        NARRATIVE_BRIEF_VERSION,
    )
    if session is not None:
        cached = cache_get(session, cache_key, NarrativeBriefModel)
        if cached is not None:
            provider.tracker.record_cache_hit()
            return cached
    piece = await provider.complete_structured(
        NarrativeBriefModel,
        NARRATIVE_BRIEF_SYSTEM,
        prompt,
        max_tokens=8000,
        model=model,
    )
    if session is not None:
        cache_put(
            session,
            cache_key,
            piece,
            model=model,
            task_type=task_type,
            prompt_version=NARRATIVE_BRIEF_VERSION,
        )
    return piece


async def _shorten_if_over(
    ctx: BriefContext,
    bundles: list[ClusterBundle],
    provider: LLMProvider,
    prompt: str,
    model: str,
    session: Session | None,
    piece: NarrativeBriefModel,
) -> NarrativeBriefModel:
    """One bounded retry when the brief would publish over its maximum.

    The writer is asked to cut its own draft under a hard ceiling — text is
    never truncated here. The shortened draft is kept only if it is shorter
    AND no publication's citations fall below min(2, its draft count);
    otherwise (or if the retry fails) the original stands and the scorecard
    reports the length. The retry is cached on the prompt, draft and target,
    so a rerun never re-spends it; a failed retry is not attempted again for
    the same run (the same ``ctx``) in a recomposition round.
    """
    band = length_band(ctx)
    total = expected_total_words(assemble_narrative(ctx, piece))
    if total <= band.max_words:
        return piece
    if id(ctx) in _FAILED_RETRY_RUNS:
        logger.warning("length retry already failed this run; keeping the %d-word draft", total)
        return piece
    body = word_count(piece.article_markdown)
    target = body_target(ctx, total - body, band)
    logger.info(
        "narrative brief would run %d words (max %d); asking for a %d-word body",
        total,
        band.max_words,
        target.ceiling,
    )
    retry_prompt = _length_retry_prompt(prompt, piece, body, target)
    try:
        shorter = await _write(provider, retry_prompt, model, session, _LENGTH_RETRY_TASK)
    except Exception as exc:
        logger.warning("length retry failed (%s); keeping the draft", type(exc).__name__)
        _mark_retry_failed(ctx)
        return piece
    reason = _retry_rejection(ctx, bundles, piece, shorter, total)
    if reason:
        logger.warning("length retry rejected (%s); keeping the %d-word draft", reason, total)
        return piece
    shorter_total = expected_total_words(assemble_narrative(ctx, shorter))
    if shorter_total > band.max_words:
        logger.warning("length retry still runs %d words; using it", shorter_total)
    return shorter


def _length_retry_prompt(
    prompt: str, piece: NarrativeBriefModel, body: int, target: BodyTarget
) -> str:
    """The writer's own prompt plus the cut instruction: its content — the
    draft and the target — is the retry's cache key."""
    return (
        prompt
        + NARRATIVE_LENGTH_RETRY.format(
            words=body,
            ceiling=target.ceiling,
            min_words=target.min_words,
            max_words=target.max_words,
            draft=piece.article_markdown.strip(),
        )
        + _RETRY_CITATION_RULE
    )


def _retry_rejection(
    ctx: BriefContext,
    bundles: list[ClusterBundle],
    piece: NarrativeBriefModel,
    shorter: NarrativeBriefModel,
    total: int,
) -> str:
    """Why the shortened draft must not replace the original ("" if it may)."""
    url_sources = _url_sources(bundles)
    before = cited_counts(piece.article_markdown, url_sources)
    after = cited_counts(shorter.article_markdown, url_sources)
    thinned = _thinned_sources(before, after)
    if thinned:
        return "thins citations for " + ", ".join(thinned)
    if expected_total_words(assemble_narrative(ctx, shorter)) >= total:
        return "not shorter"
    return ""


def _mark_retry_failed(ctx: BriefContext) -> None:
    key = id(ctx)
    if key not in _FAILED_RETRY_RUNS:
        _FAILED_RETRY_RUNS.add(key)
        # Forget the run when its context is collected, so a recycled id
        # never suppresses a later run's retry.
        weakref.finalize(ctx, _FAILED_RETRY_RUNS.discard, key)


async def compose_narrative_brief(
    ctx: BriefContext,
    provider: LLMProvider,
    session: Session | None = None,
    revision_notes: list[str] | None = None,
) -> tuple[str, str, int, int]:
    """Compose the single-article brief.

    Returns (markdown, executive_summary, word_count, read_minutes) — the
    same contract as ``compose_brief``. Raises on provider failure; the
    caller falls back to the sectioned composer. Cached on the prompt's
    content so a same-day rerun with unchanged clusters costs no Claude call.
    """
    bundles = ctx.bundles[: max(1, ctx.max_story_clusters)]
    prompt = build_narrative_prompt(ctx, bundles)
    if revision_notes:
        # A prior draft failed review; the new article must comply. Folding
        # the corrections into the prompt also changes the cache key, so the
        # rejected draft is never served from cache.
        corrections = "\n".join(f"- {note}" for note in revision_notes)
        prompt += (
            "\n\nA PRIOR DRAFT WAS REJECTED BY EDITORIAL REVIEW. The new "
            "article MUST comply with every correction below — typically by "
            "omitting the unsupported material entirely. Never mention the "
            "review, the corrections, or verification status in the article "
            "itself; the published piece carries no editorial notes or "
            "disclaimers:\n" + corrections
        )
    model = provider.model_for("brief_composition")
    piece = await _write(provider, prompt, model, session)
    piece = await _shorten_if_over(ctx, bundles, provider, prompt, model, session, piece)
    markdown = assemble_narrative(ctx, piece)
    words = word_count(markdown)
    minutes = estimate_read_minutes(words, ctx.words_per_minute)
    date_str = ctx.briefing_date.strftime("%A, %B %d, %Y")
    header = f"Estimated reading time: {minutes} minutes  "
    markdown = markdown.replace(f"## {date_str}\n", f"## {date_str}\n\n{header}", 1)
    # The 60-second view stays deterministic: it feeds the dashboard/email
    # preview and must exist even if the article's own opening is discursive.
    exec_summary = _sixty_second_brief(bundles)
    return markdown, exec_summary, words, minutes
