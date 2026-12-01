"""Daily brief composition.

Assembles the eleven-section brief deterministically from per-cluster LLM
syntheses, ranking signals, and source health. The composer controls structure,
citations, and honesty guarantees; the LLM only ever wrote the per-cluster
prose that feeds it. Depth scales with available material to hit the
configured word target.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime

from app.clustering.cluster import ClusterDraft
from app.domain.enums import ArticleType, AuthStatus, ErrorCategory
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    RankingSignals,
    RetrievedArticle,
)
from app.normalization import estimate_read_minutes, word_count

SECTION_CATEGORIES = {
    "markets": "MARKETS, ECONOMY, AND THE FED",
    "companies": "COMPANIES AND INDUSTRIES",
    "politics": "US POLITICS AND POLICY",
    "world": "THE WORLD",
    "technology": "TECHNOLOGY AND EMERGING RISKS",
}

SOURCE_DISPLAY = {
    "ny_post": "New York Post",
    "washington_post": "Washington Post",
    "ny_times": "New York Times",
    "wsj": "Wall Street Journal",
    "financial_times": "Financial Times",
    "synthetic": "Synthetic Source",
}


@dataclass
class ClusterBundle:
    """Everything the composer needs about one ranked cluster."""

    cluster: ClusterDraft
    synthesis: ClusterSynthesisModel
    signals: RankingSignals
    score: float
    summaries: dict[str, ArticleSummaryModel] = field(default_factory=dict)

    @property
    def category(self) -> str:
        s = self.signals
        candidates = {
            "markets": s.economic_significance + s.banking_relevance + s.systemic_risk,
            "companies": s.corporate_significance,
            "politics": s.policy_significance,
            "world": s.international_significance,
            "technology": s.technology_relevance,
        }
        best = max(candidates.items(), key=lambda kv: kv[1])
        return best[0] if best[1] > 0.15 else "companies"


@dataclass
class SourceHealth:
    """Per-source outcome for the brief's SOURCE HEALTH footer.

    Two distinct counts, named to stay distinct: review #7 caught a header
    saying 44 articles while the footer's per-source lines summed to 71 —
    both were labeled "reviewed" but one was the raw collected count."""

    source_name: str
    ok: bool
    auth_status: AuthStatus
    # Articles that entered the corpus (post off-topic/stale-edition
    # filters). The footer renders this; per-source sums equal the header.
    reviewed_count: int
    # Articles the collector retrieved before filtering (collection health).
    collected_count: int = 0
    error_category: ErrorCategory | None = None
    safe_message: str = ""
    # False when no covered cluster carries this source: the footer must
    # say so instead of "OK" (review #7: FT claimed "OK — 13 articles
    # reviewed" over a brief containing zero FT citations).
    represented_in_covered: bool = True
    # True when the source delivered fewer same-day corpus articles than
    # the OK threshold. Two articles must never wear an OK badge (review
    # round 8: "a collection problem wearing an OK badge").
    low_volume: bool = False


@dataclass
class BriefContext:
    briefing_date: datetime
    bundles: list[ClusterBundle]
    source_health: list[SourceHealth]
    articles_reviewed: int
    previous_titles: set[str] = field(default_factory=set)
    words_per_minute: int = 220
    target_min_words: int = 3000
    target_max_words: int = 3800
    # How many ranked clusters the brief covers at all. Everything below the
    # cut is reviewed but not written about — the first live brief covered
    # all 63 clusters and ran to 11,100 words.
    max_story_clusters: int = 12
    # Total clusters found before the coverage cut (bundles may already be
    # budgeted upstream, since only covered clusters get syntheses).
    clusters_identified: int = 0
    # Degraded mode: the LLM became unavailable mid-run; syntheses are
    # deterministic digests of validated summaries and must be disclosed.
    degraded: bool = False
    degraded_reason: str = ""
    # One header line stating how the brief was made when it is not the
    # full-text, LLM-written default (RSS abstracts, offline digest). The
    # reader is told plainly what kind of brief this is.
    mode_note: str = ""
    # URLs cited by deterministic frame sections appended outside the
    # covered bundles (the roundup) — the validator accepts them as known
    # while still applying every per-link check.
    extra_citation_urls: set[str] = field(default_factory=set)


def mode_note_lines(ctx: BriefContext) -> list[str]:
    """The header line disclosing a non-default brief mode, if any."""
    return ["", f"*{ctx.mode_note.strip()}*"] if ctx.mode_note.strip() else []


def display_source(name: str) -> str:
    return SOURCE_DISPLAY.get(name, name)


# Trailing tokens after which a period does not end the sentence. Naive
# `split(". ")` cut the live brief mid-thought at "the safety of U.S." —
# a truncated sentence reads as an editing error.
_ABBREVIATIONS = frozenset(
    [
        "u.s", "u.k", "u.n", "e.u", "mr", "mrs", "ms", "dr", "gen", "sen", "rep",
        "gov", "st", "jr", "sr", "no", "vs", "inc", "co", "corp", "ltd", "fig",
    ]
)  # fmt: skip


def first_sentence(text: str) -> str:
    """The first full sentence of ``text``, abbreviation-aware.

    Falls back to the whole (stripped) text when no safe boundary exists.
    """
    cleaned = " ".join((text or "").split())
    for match in re.finditer(r"\.(?=\s)", cleaned):
        before = cleaned[: match.start()]
        last_word = before.rsplit(None, 1)[-1] if before.split() else ""
        token = last_word.lower().lstrip("(\"'").rstrip(".")
        if token in _ABBREVIATIONS or re.fullmatch(r"[a-z]", token):
            continue  # "U.S." / "J." style initials — not a sentence end
        return before.rstrip(".")
    return cleaned.rstrip(".")


def _citation_links(bundle: ClusterBundle, limit: int = 5) -> str:
    """One link per *publication*, first article wins.

    Per-article links rendered "Financial Times · Financial Times" whenever a
    cluster held two articles from the same paper (live brief 07-27).
    """
    parts: list[str] = []
    seen_labels: set[str] = set()
    for art in bundle.cluster.articles:
        if len(parts) >= limit:
            break
        label = display_source(art.source_name)
        if art.article_type in (ArticleType.OPINION, ArticleType.EDITORIAL):
            label += ", opinion"
        if label in seen_labels:
            continue
        seen_labels.add(label)
        parts.append(f"[{label}]({art.canonical_url or art.url})")
    return " · ".join(parts)


def _opinion_note(bundle: ClusterBundle) -> str:
    opinion = [
        a
        for a in bundle.cluster.articles
        if a.article_type in (ArticleType.OPINION, ArticleType.EDITORIAL)
    ]
    if not opinion:
        return ""
    names = ", ".join(sorted({display_source(a.source_name) for a in opinion}))
    return f" *(Includes opinion content from {names}, labeled as such.)*"


def _cluster_block(bundle: ClusterBundle, depth: str = "full", expansion: int = 0) -> str:
    syn = bundle.synthesis
    lines = [f"### {syn.neutral_headline}", ""]
    lines.append(syn.what_happened.strip())
    if syn.whats_new and depth == "full":
        lines.append(f"\n**What's new:** {syn.whats_new.strip()}")
    if syn.why_it_matters.strip():
        lines.append(f"\n**Why it matters:** {syn.why_it_matters.strip()}")
    if depth == "full":
        if syn.factual_agreement and expansion >= 1:
            lines.append(f"\n**Where the coverage agrees:** {syn.factual_agreement.strip()}")
        if syn.emphasis_differences or syn.framing_differences:
            framing = " ".join(x for x in (syn.emphasis_differences, syn.framing_differences) if x)
            lines.append(f"\n**Coverage notes:** {framing.strip()}")
        if syn.unique_facts:
            lines.append("\n**Uniquely reported:** " + " ".join(syn.unique_facts[:3]))
        if syn.uncertainties:
            lines.append(f"\n**Open questions:** {syn.uncertainties.strip()}")
    # Adaptive depth: per-publication detail when the brief runs under target.
    if expansion >= 1 and len(bundle.cluster.articles) >= 2:
        pub_lines = []
        for art in bundle.cluster.articles[:5]:
            s = bundle.summaries.get(art.url)
            if s is None:
                continue
            detail = s.one_sentence_summary.strip()
            if expansion >= 2 and s.why_it_matters:
                detail += f" {s.why_it_matters.strip()}"
            pub_lines.append(f"- **{display_source(art.source_name)}:** {detail}")
        if pub_lines:
            lines.append("\n**What each publication reports:**\n" + "\n".join(pub_lines))
    if expansion >= 2:
        facts: list[str] = []
        for art in bundle.cluster.articles[:3]:
            s = bundle.summaries.get(art.url)
            if s is None:
                continue
            facts.extend(f.fact for f in s.key_facts[:2])
        if facts:
            deduped = list(dict.fromkeys(facts))[:5]
            lines.append("\n**Key facts:**\n" + "\n".join(f"- {f}" for f in deduped))
    covered = ", ".join(display_source(s) for s in sorted(bundle.cluster.sources))
    lines.append(f"\n*Covered by: {covered}.*{_opinion_note(bundle)}")
    lines.append(f"\nSources: {_citation_links(bundle)}")
    return "\n".join(lines)


def _sixty_second_brief(bundles: list[ClusterBundle]) -> str:
    # Hard cap of five: the 60-second brief is a glance, not a table of
    # contents (user feedback on the first live brief).
    lines = []
    for b in bundles[:5]:
        opening = first_sentence(b.synthesis.what_happened)
        lines.append(f"- **{b.synthesis.neutral_headline}** — {opening}. {_citation_links(b, 1)}")
    return "\n".join(lines)


def _five_things(bundles: list[ClusterBundle]) -> str:
    blocks = []
    for i, b in enumerate(bundles[:5], 1):
        syn = b.synthesis
        covered = ", ".join(display_source(s) for s in sorted(b.cluster.sources))
        blocks.append(
            f"**{i}. {syn.neutral_headline}**\n\n"
            f"{syn.what_happened.strip()} {syn.why_it_matters.strip()}\n\n"
            # These stories no longer reappear in the category sections, so
            # the coverage disclosure (which validation checks against source
            # health) must live here.
            f"*Covered by: {covered}.*{_opinion_note(b)}\n\n"
            f"Sources: {_citation_links(b)}"
        )
    return "\n\n".join(blocks)


def _framing_section(bundles: list[ClusterBundle]) -> str:
    notable = [
        b
        for b in bundles
        if len(b.cluster.sources) >= 2
        and (b.synthesis.emphasis_differences or b.synthesis.framing_differences)
    ][:5]
    if not notable:
        return (
            "No multi-source story today produced a meaningful difference in framing; "
            "coverage differences were limited to story selection."
        )
    blocks = []
    for b in notable:
        text = " ".join(
            x for x in (b.synthesis.emphasis_differences, b.synthesis.framing_differences) if x
        )
        blocks.append(
            f"- **{b.synthesis.neutral_headline}:** {text.strip()} {_citation_links(b, 2)}"
        )
    return "\n".join(blocks)


def _changed_since_yesterday(ctx: BriefContext, bundles: list[ClusterBundle]) -> str:
    if not ctx.previous_titles:
        return "No prior briefing is available for comparison; all stories above are new to this brief."
    updates = [
        b
        for b in bundles
        if b.signals.continuing_story_update > 0 or b.cluster.canonical_title in ctx.previous_titles
    ][:6]
    if not updates:
        return "No story from yesterday's brief had a material development today."
    return "\n".join(
        f"- **{b.synthesis.neutral_headline}** — {(b.synthesis.whats_new or 'Coverage continues.').strip()} "
        f"{_citation_links(b, 2)}"
        for b in updates
    )


def _read_in_full(bundles: list[ClusterBundle]) -> str:
    picks: list[tuple[float, RetrievedArticle, str]] = []
    seen_urls: set[str] = set()
    for b in bundles:
        best = max(b.cluster.articles, key=lambda a: (a.word_count, a.prominence_score))
        url = best.canonical_url or best.url
        if url in seen_urls:
            continue
        seen_urls.add(url)
        reason = first_sentence(b.synthesis.why_it_matters) or "notably thorough coverage"
        picks.append((b.score, best, reason))
    picks = picks[:8]
    lines = []
    for _, art, reason in picks:
        label = display_source(art.source_name)
        tag = (
            " (opinion)" if art.article_type in (ArticleType.OPINION, ArticleType.EDITORIAL) else ""
        )
        lines.append(
            f"- [{art.headline}]({art.canonical_url or art.url}) — {label}{tag}. {reason}."
        )
    return "\n".join(lines) if lines else "No standout single reads today."


def _source_health_section(health: list[SourceHealth]) -> str:
    lines = []
    for h in sorted(health, key=lambda x: x.source_name):
        name = display_source(h.source_name)
        if h.ok and not h.represented_in_covered:
            lines.append(
                f"- **{name}**: processed — {h.reviewed_count} articles reviewed, "
                "but not represented in today's brief."
            )
        elif h.ok and h.low_volume:
            lines.append(
                f"- **{name}**: DEGRADED (low volume) — {h.reviewed_count} articles reviewed."
            )
        elif h.ok:
            lines.append(f"- **{name}**: OK — {h.reviewed_count} articles reviewed.")
        elif h.auth_status in (AuthStatus.AUTH_REQUIRED, AuthStatus.MFA_REQUIRED):
            lines.append(
                f"- **{name}**: NOT PROCESSED — reauthentication required. "
                f"Run `python -m app.cli auth-init` and sign in to {name}."
            )
        else:
            reason = h.safe_message or (
                h.error_category.value if h.error_category else "unknown error"
            )
            lines.append(f"- **{name}**: NOT PROCESSED — {reason}.")
    return "\n".join(lines)


def compose_brief(ctx: BriefContext) -> tuple[str, str, int, int]:
    """Compose the brief. Returns (markdown, executive_summary, word_count, read_minutes)."""
    # The brief covers only the top-ranked clusters; the rest were reviewed
    # and deliberately left out (the honest count still appears up top).
    bundles = ctx.bundles[: max(1, ctx.max_story_clusters)]
    ok_sources = [h for h in ctx.source_health if h.ok]
    date_str = ctx.briefing_date.strftime("%A, %B %d, %Y")

    # The top five get their full treatment in "Five Things"; repeating them
    # in the category sections doubled the first live brief's length.
    top_five = bundles[:5]
    top_five_ids = {id(b) for b in top_five}
    by_category: dict[str, list[ClusterBundle]] = {k: [] for k in SECTION_CATEGORIES}
    for b in bundles:
        if id(b) not in top_five_ids:
            by_category[b.category].append(b)

    def category_section(key: str, expansion: int) -> str:
        items = by_category[key]
        if not items:
            return "_No further significant developments beyond the top stories._"
        blocks = [
            _cluster_block(b, depth="full" if i < 4 else "short", expansion=expansion)
            for i, b in enumerate(items[:6])
        ]
        return "\n\n".join(blocks)

    exec_summary = _sixty_second_brief(bundles)

    degraded_notice = ""
    if ctx.degraded:
        reason = f" ({ctx.degraded_reason})" if ctx.degraded_reason else ""
        degraded_notice = (
            "> **Degraded brief.** The Claude model became unavailable during this "
            f"run{reason}. Story sections below are deterministic digests of validated "
            "article summaries; no cross-publication framing comparison or final "
            "editorial review was performed. All citations link to the original "
            "articles as usual.\n"
        )

    def assemble(expansion: int) -> str:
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
        ]
        if degraded_notice:
            parts += [degraded_notice, ""]
        parts += [
            "## 1. THE 60-SECOND BRIEF",
            "",
            exec_summary,
            "",
            "## 2. THE FIVE THINGS THAT MATTER MOST",
            "",
            _five_things(bundles),
            "",
            "## 3. MARKETS, ECONOMY, AND THE FED",
            "",
            category_section("markets", expansion),
            "",
            "## 4. COMPANIES AND INDUSTRIES",
            "",
            category_section("companies", expansion),
            "",
            "## 5. US POLITICS AND POLICY",
            "",
            category_section("politics", expansion),
            "",
            "## 6. THE WORLD",
            "",
            category_section("world", expansion),
            "",
            "## 7. TECHNOLOGY AND EMERGING RISKS",
            "",
            category_section("technology", expansion),
            "",
            "## 8. HOW THE FIVE PUBLICATIONS DIFFER",
            "",
            _framing_section(bundles),
            "",
            "## 9. WHAT CHANGED SINCE YESTERDAY",
            "",
            _changed_since_yesterday(ctx, bundles),
            "",
            "## 10. READ THESE IN FULL",
            "",
            _read_in_full(bundles),
            "",
            "## 11. SOURCE HEALTH",
            "",
            _source_health_section(ctx.source_health),
            "",
        ]
        return "\n".join(parts)

    # Adaptive depth: start compact, expand toward the minimum — but never
    # past the maximum. The ceiling is a hard limit, not advisory: the first
    # live brief ran to 11,100 words against a 3,800 ceiling.
    markdown = assemble(0)
    for expansion in (1, 2):
        if word_count(markdown) >= ctx.target_min_words:
            break
        candidate = assemble(expansion)
        if word_count(candidate) > ctx.target_max_words:
            break  # keep the compact version rather than overshoot
        markdown = candidate

    words = word_count(markdown)
    minutes = estimate_read_minutes(words, ctx.words_per_minute)
    header = f"Estimated reading time: {minutes} minutes  "
    markdown = markdown.replace(f"## {date_str}\n", f"## {date_str}\n\n{header}", 1)
    return markdown, exec_summary, words, minutes
