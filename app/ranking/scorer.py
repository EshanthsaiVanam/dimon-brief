"""Transparent, configurable importance ranking.

Every cluster gets a ``RankingSignals`` breakdown (each component in [0, 1]);
the final score is a weighted sum with weights from configuration, so a ranking
can always be inspected and explained. Sensational wording carries no weight —
signals derive from coverage breadth, prominence, recency, and topical
relevance keywords, not exclamation or adjectives.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from app.clustering.cluster import ClusterDraft
from app.config import DEFAULT_RANKING_WEIGHTS
from app.domain.enums import ArticleType
from app.domain.models import RankingSignals

_TOPIC_KEYWORDS: dict[str, frozenset[str]] = {
    "economic_significance": frozenset(
        [
            "fed",
            "federal",
            "reserve",
            "inflation",
            "gdp",
            "recession",
            "rates",
            "treasury",
            "yields",
            "unemployment",
            "cpi",
            "tariff",
            "tariffs",
            "economy",
            "economic",
            "stimulus",
            "deficit",
            "jobs",
            "payrolls",
        ]
    ),
    "corporate_significance": frozenset(
        [
            "earnings",
            "merger",
            "acquisition",
            "ceo",
            "ipo",
            "bankruptcy",
            "layoffs",
            "dividend",
            "buyback",
            "shareholder",
            "revenue",
            "profit",
            "guidance",
            "takeover",
            "deal",
        ]
    ),
    "policy_significance": frozenset(
        [
            "congress",
            "senate",
            "house",
            "white",
            "legislation",
            "regulation",
            "bill",
            "executive",
            "court",
            "supreme",
            "ruling",
            "policy",
            "administration",
            "regulatory",
            "law",
            "veto",
        ]
    ),
    "international_significance": frozenset(
        [
            "china",
            "russia",
            "ukraine",
            "europe",
            "eu",
            "nato",
            "iran",
            "israel",
            "gaza",
            "taiwan",
            "trade",
            "sanctions",
            "diplomacy",
            "war",
            "military",
            "missile",
            "summit",
            "un",
            # Major-nation and natural-disaster vocabulary: these tokens only
            # RESCUE stories (a deadly Japan earthquake was dropped on
            # 2026-07-29 because "shopping mall" fired the off-topic filter
            # and nothing here recognized the story as world news).
            "japan",
            "japanese",
            "tokyo",
            "korea",
            "korean",
            "india",
            "earthquake",
            "tsunami",
            "hurricane",
            "wildfire",
            "wildfires",
        ]
    ),
    "systemic_risk": frozenset(
        [
            "contagion",
            "default",
            "crisis",
            "liquidity",
            "solvency",
            "systemic",
            "collapse",
            "bailout",
            "bank",
            "run",
            "stress",
            "derivative",
            "leverage",
        ]
    ),
    "banking_relevance": frozenset(
        [
            "bank",
            "banks",
            "banking",
            "jpmorgan",
            "goldman",
            "citigroup",
            "morgan",
            "wells",
            "fargo",
            "lending",
            "deposits",
            "credit",
            "loans",
            "basel",
            "capital",
            "fdic",
            "occ",
        ]
    ),
    "technology_relevance": frozenset(
        [
            "ai",
            "artificial",
            "intelligence",
            "chip",
            "chips",
            "semiconductor",
            "cyber",
            "cybersecurity",
            "software",
            "cloud",
            "data",
            "model",
            "openai",
            "anthropic",
            "nvidia",
            "quantum",
        ]
    ),
    # Negative bucket: sports, entertainment, lifestyle, and local crime do
    # not belong in a finance/geopolitics brief (user feedback on the first
    # live brief, which carried sports and local-crime stories from the one
    # source that bypasses editorial triage). Deliberately concrete tokens —
    # nothing that also appears in market or policy coverage.
    "off_topic_penalty": frozenset(
        [
            "nfl",
            "nba",
            "mlb",
            "nhl",
            "playoff",
            "playoffs",
            "touchdown",
            "quarterback",
            "inning",
            "knicks",
            "yankees",
            "mets",
            "dodgers",
            "stadium",
            "celebrity",
            "hollywood",
            "kardashian",
            "actor",
            "actress",
            "singer",
            "rapper",
            "grammys",
            "oscars",
            "premiere",
            "recipe",
            "recipes",
            "horoscope",
            "kardashians",
            "dating",
            "streaker",
            "gifts",
            "giveaway",
            "coupon",
            "skincare",
            "makeup",
            "bestsellers",
            "robbery",
            "burglary",
            "stabbing",
            "shoplifting",
            "arraigned",
            "mugging",
            "larceny",
            "nypd",
            "obituary",
            "obituaries",
            "football",
            "baseball",
            "basketball",
            "hockey",
            "golf",
            "tennis",
            "olympics",
            "touchdowns",
            "cornerback",
            "linebacker",
        ]
    ),
}

# Multi-word off-topic markers — token matching cannot see these ("cause of
# death" carried a sports obituary into the review-#5 brief). Substring
# matched; each phrase chosen so it does not occur in markets, policy, or
# conflict coverage. The no-substantive-topic guard still applies.
_OFF_TOPIC_PHRASES: tuple[str, ...] = (
    "cause of death",
    "death certificate",
    "dies at the age",
    "died at the age",
    "passed away",
    "pro bowl",
    "super bowl",
    "world series",
    "hall of fame",
    "home run",
    "grand slam",
    "training camp",
    "box office",
    "red carpet",
    # Shopping-guide voice, replacing the bare "shopping" token: a deadly
    # earthquake story was dropped on 2026-07-29 because its body said
    # "shopping mall" and no substantive bucket knew Japan or earthquakes.
    "shopping guide",
    "shopping editor",
    "shopping deals",
    "prime day",
)

TOTAL_SOURCES = 5


def _keyword_score(text: str, keywords: frozenset[str]) -> float:
    # Word extraction, not whitespace split: "chips," must match "chips"
    # (trailing punctuation hid keyword hits from every bucket).
    tokens = set(re.findall(r"[a-z0-9']+", text.lower()))
    hits = len(tokens & keywords)
    return min(1.0, hits / 3.0)


def _off_topic_score(text: str) -> float:
    """Token hits plus multi-word phrase hits, same 3-hit saturation."""
    lowered = text.lower()
    phrase_hits = sum(1 for p in _OFF_TOPIC_PHRASES if p in lowered)
    token_score = _keyword_score(text, _TOPIC_KEYWORDS["off_topic_penalty"])
    return min(1.0, token_score + phrase_hits / 3.0)


def _recency_score(cluster: ClusterDraft, now: datetime) -> float:
    stamps = [a.published_at for a in cluster.articles if a.published_at is not None]
    if not stamps:
        return 0.5
    newest = max(stamps)
    if newest.tzinfo is None:
        newest = newest.replace(tzinfo=UTC)
    age_hours = max(0.0, (now - newest).total_seconds() / 3600)
    return max(0.0, 1.0 - age_hours / 36.0)


def compute_signals(
    cluster: ClusterDraft,
    now: datetime | None = None,
    previously_covered: bool = False,
    has_new_development: bool = True,
) -> RankingSignals:
    now = now or datetime.now(UTC)
    text = " ".join(f"{a.headline} {a.body_text[:800]}" for a in cluster.articles)

    n_sources = len(cluster.sources)
    all_opinion = all(
        a.article_type in (ArticleType.OPINION, ArticleType.EDITORIAL) for a in cluster.articles
    )

    def section_weight(article) -> float:
        probe = (article.section or "").lower()
        if "front" in probe or article.prominence_score >= 0.85:
            return 1.0
        if any(t in probe for t in ("business", "financ", "market", "econom")):
            return 0.7
        return 0.2

    signals = RankingSignals(
        section_priority=max((section_weight(a) for a in cluster.articles), default=0.0),
        cross_source_coverage=min(1.0, (n_sources - 1) / (TOTAL_SOURCES - 1)),
        homepage_prominence=min(
            1.0, max((a.prominence_score for a in cluster.articles), default=0.0)
        ),
        recency=_recency_score(cluster, now),
        new_development=1.0 if has_new_development else 0.0,
        original_reporting=1.0
        if any(a.article_type == ArticleType.REPORTING for a in cluster.articles)
        else 0.0,
        continuing_story_update=1.0 if (previously_covered and has_new_development) else 0.0,
        opinion_penalty=1.0 if all_opinion else 0.0,
        **{
            name: (
                _off_topic_score(text) if name == "off_topic_penalty" else _keyword_score(text, kw)
            )
            for name, kw in _TOPIC_KEYWORDS.items()
        },
    )
    return signals


def importance_score(signals: RankingSignals, weights: dict[str, float] | None = None) -> float:
    """Weighted sum of signal components. Unknown weight keys are ignored."""
    w = dict(DEFAULT_RANKING_WEIGHTS)
    if weights:
        w.update({k: v for k, v in weights.items() if k in w})
    data = signals.model_dump()
    return round(sum(w[k] * data[k] for k in w), 4)


def is_off_topic_article(headline: str, body: str) -> bool:
    """Off-topic beyond redemption: excluded before clustering.

    Sources that bypass editorial triage (RSS) can deliver shopping guides
    and celebrity items straight into the corpus — a Page Six shopping story
    reached the brief that way (AI review #3), and a sports obituary evaded
    token matching via "cause of death" phrasing (review #5). Dropped only
    when off-topic tokens or phrases hit AND no substantive topic bucket
    registers at all; a sports story with market impact keeps its market
    vocabulary and survives.
    """
    text = f"{headline} {body[:800]}"
    if _off_topic_score(text) <= 0:
        return False
    return all(
        _keyword_score(text, keywords) == 0
        for name, keywords in _TOPIC_KEYWORDS.items()
        if name != "off_topic_penalty"
    )


def is_priority_article(article) -> bool:
    """Front-page or business/markets placement — the stories a paper's
    representation must be built from."""
    probe = (article.section or "").lower()
    if "front" in probe or article.prominence_score >= 0.85:
        return True
    return any(t in probe for t in ("business", "financ", "market", "econom"))


def covered_cluster_indices(
    ranked: list[tuple[ClusterDraft, RankingSignals, float]],
    budget: int,
    min_per_source: int = 1,
) -> list[int]:
    """Indices (rank order) of the clusters the brief will cover.

    Top-``budget`` by rank, then a representation floor: every source that
    delivered articles contributes at least ``min_per_source`` covered
    clusters, its best-ranked ones promoted past the budget when necessary.
    A five-paper brief with zero NYT clusters misrepresents the day even
    when the ranking is honest (AI review, 07-28).

    The floor never promotes an off-topic-penalized cluster: an honestly
    under-represented source beats obituary/sports filler standing in for
    its coverage (review #5 promoted a sports obituary this way). Opinion-
    only clusters are likewise skipped (review #7: an opinion column held a
    scarce covered slot) — unless the source offers nothing else, in which
    case its best opinion cluster still beats silent absence.
    """
    chosen = list(range(min(max(1, budget), len(ranked))))
    if min_per_source <= 0:
        return chosen
    counts: dict[str, int] = {}
    for i in chosen:
        for source in ranked[i][0].sources:
            counts[source] = counts.get(source, 0) + 1
    all_sources = {s for cluster, _, _ in ranked for s in cluster.sources}
    for source in sorted(all_sources):
        while counts.get(source, 0) < min_per_source:
            eligible = [
                i
                for i in range(len(ranked))
                if i not in chosen
                and source in ranked[i][0].sources
                and ranked[i][1].off_topic_penalty <= 0
            ]
            candidates = [i for i in eligible if ranked[i][1].opinion_penalty <= 0]
            if not candidates:
                candidates = eligible
            if not candidates:
                break
            # Prefer the source's front-page/business clusters: quota slots
            # represent the paper's own priorities, not its leftovers.
            promoted = next(
                (
                    i
                    for i in candidates
                    if any(
                        a.source_name == source and is_priority_article(a)
                        for a in ranked[i][0].articles
                    )
                ),
                candidates[0],
            )
            chosen.append(promoted)
            for s in ranked[promoted][0].sources:
                counts[s] = counts.get(s, 0) + 1
    return sorted(chosen)


def rank_clusters(
    clusters: list[ClusterDraft],
    weights: dict[str, float] | None = None,
    now: datetime | None = None,
    previously_covered_titles: set[str] | None = None,
) -> list[tuple[ClusterDraft, RankingSignals, float]]:
    """Rank clusters by importance, descending. Deterministic tiebreak on title."""
    prev = previously_covered_titles or set()
    ranked: list[tuple[ClusterDraft, RankingSignals, float]] = []
    for cluster in clusters:
        was_covered = cluster.canonical_title in prev
        signals = compute_signals(cluster, now=now, previously_covered=was_covered)
        ranked.append((cluster, signals, importance_score(signals, weights)))
    ranked.sort(key=lambda item: (-item[2], item[0].canonical_title))
    return ranked
