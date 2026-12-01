"""Duplicate detection and story clustering.

Hybrid, deterministic method:
1. Exact duplicates: identical content hash or canonical URL → collapse.
2. Syndication: near-identical body similarity (> SYNDICATED_THRESHOLD).
3. Same event: combined lexical + entity similarity above SAME_EVENT_THRESHOLD,
   within a time window.
4. Ambiguous band (between AMBIGUOUS_LOW and SAME_EVENT_THRESHOLD) may be
   adjudicated by an LLM; without an adjudicator the pair stays separate —
   stories are never merged merely for sharing a company or person.

Greedy agglomerative assignment in deterministic order (source, headline).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta

from app.clustering.similarity import (
    cosine_similarity,
    extract_entities,
    lexical_vector,
    pair_similarity,
)
from app.domain.enums import ClusterRelation
from app.domain.models import RetrievedArticle
from app.normalization import normalize_headline, normalize_url

# Thresholds calibrated against the synthetic corpus (see tests/unit/test_clustering.py):
# same-event pairs score ~0.16-0.33, unrelated pairs ~0.05-0.21 with this metric.
SYNDICATED_THRESHOLD = 0.90
SAME_EVENT_THRESHOLD = 0.22
AMBIGUOUS_LOW = 0.15
TIME_WINDOW_HOURS = 48

Adjudicator = Callable[[RetrievedArticle, RetrievedArticle], bool]

# Page furniture that has shipped as an article "headline" before (the
# page-title-not-headline trap). Never let it name a cluster: review #7's
# run report carried a cluster titled literally "Factiva".
_JUNK_TITLES = frozenset({"factiva", "dow jones", "dow jones newswires", "dow jones factiva"})


@dataclass
class ClusterDraft:
    """A cluster of articles about one underlying event, pre-persistence."""

    articles: list[RetrievedArticle] = field(default_factory=list)
    relations: dict[str, ClusterRelation] = field(default_factory=dict)  # url -> relation
    similarities: dict[str, float] = field(default_factory=dict)  # url -> score vs seed
    # Set by the purity pass when the cluster still reads as a broad theme
    # rather than one event. Composition treats these with extra caution and
    # the publication gate refuses to publish over them.
    heterogeneous: bool = False

    @property
    def seed(self) -> RetrievedArticle:
        return self.articles[0]

    @property
    def sources(self) -> set[str]:
        return {a.source_name for a in self.articles}

    @property
    def canonical_title(self) -> str:
        # Prefer the most prominent article whose headline reads like a real
        # headline; page furniture ("Factiva") and stub titles never name a
        # cluster even when their article is the most prominent (review #7).
        def plausible(a: RetrievedArticle) -> bool:
            headline = a.headline.strip()
            return len(headline.split()) >= 3 and headline.lower() not in _JUNK_TITLES

        pool = [a for a in self.articles if plausible(a)] or self.articles
        best = max(pool, key=lambda a: (a.prominence_score, -len(a.headline)))
        return best.headline

    def comparison_text(self, article: RetrievedArticle) -> str:
        return f"{article.headline}. {article.body_text[:1500]}"


def _within_window(a: RetrievedArticle, b: RetrievedArticle) -> bool:
    if a.published_at is None or b.published_at is None:
        return True
    return abs(a.published_at - b.published_at) <= timedelta(hours=TIME_WINDOW_HOURS)


def dedupe_exact(articles: list[RetrievedArticle]) -> list[RetrievedArticle]:
    """Drop exact duplicates (same content hash or same canonical URL),
    keeping the most prominent instance. Runs before any LLM is invoked."""
    kept: list[RetrievedArticle] = []
    by_hash: dict[str, int] = {}
    by_url: dict[str, int] = {}
    for art in sorted(articles, key=lambda a: -a.prominence_score):
        h = art.content_hash
        u = normalize_url(art.canonical_url or art.url)
        if h and h in by_hash:
            continue
        if u and u in by_url:
            continue
        if h:
            by_hash[h] = len(kept)
        if u:
            by_url[u] = len(kept)
        kept.append(art)
    return kept


def classify_relation(similarity: float, headline_sim: float) -> ClusterRelation:
    if similarity >= SYNDICATED_THRESHOLD:
        return ClusterRelation.SYNDICATED
    if headline_sim >= 0.95 and similarity >= 0.7:
        return ClusterRelation.SYNDICATED
    if similarity >= SAME_EVENT_THRESHOLD:
        return ClusterRelation.SAME_EVENT
    return ClusterRelation.RELATED_SEPARATE


def cluster_articles(
    articles: list[RetrievedArticle],
    adjudicator: Adjudicator | None = None,
    same_event_threshold: float | None = None,
    ambiguous_low: float | None = None,
) -> list[ClusterDraft]:
    """Cluster deduplicated articles by underlying event.

    Thresholds default to the module constants but are configurable
    (``Settings.cluster_same_event_threshold``): the first live corpus made
    63 clusters from 69 articles at 0.22 — real papers word the same story
    differently, and under-merging fills the brief with near-duplicates.
    """
    join_at = SAME_EVENT_THRESHOLD if same_event_threshold is None else same_event_threshold
    ambiguous_at = AMBIGUOUS_LOW if ambiguous_low is None else ambiguous_low
    unique = dedupe_exact(articles)
    # Deterministic processing order regardless of input order.
    ordered = sorted(unique, key=lambda a: (a.source_name, normalize_headline(a.headline)))

    entities: dict[str, set[str]] = {}
    vectors: dict[str, Counter[str]] = {}
    clusters: list[ClusterDraft] = []

    def features(art: RetrievedArticle) -> tuple[set[str], Counter[str]]:
        key = art.url
        if key not in entities:
            text = f"{art.headline}. {art.body_text[:1500]}"
            entities[key] = extract_entities(text)
            vectors[key] = lexical_vector(text)
        return entities[key], vectors[key]

    def pair_score(a: RetrievedArticle, b: RetrievedArticle) -> float:
        a_entities, _ = features(a)
        b_entities, _ = features(b)
        text = ClusterDraft()
        return pair_similarity(
            text.comparison_text(a), text.comparison_text(b), a_entities, b_entities
        )

    for art in ordered:
        art_entities, _ = features(art)
        best_cluster: ClusterDraft | None = None
        best_score = 0.0
        for cluster in clusters:
            # Single-linkage: best match against ANY member, not just the seed,
            # so an outlier phrasing still joins via its closest sibling.
            cluster_score = 0.0
            for member in cluster.articles:
                if not _within_window(art, member):
                    continue
                member_entities, _ = features(member)
                score = pair_similarity(
                    cluster.comparison_text(art),
                    cluster.comparison_text(member),
                    art_entities,
                    member_entities,
                )
                cluster_score = max(cluster_score, score)
            if cluster_score > best_score:
                best_score = cluster_score
                best_cluster = cluster

        assigned = False
        if best_cluster is not None:
            if best_score >= join_at:
                assigned = True
            elif best_score >= ambiguous_at and adjudicator is not None:
                # LLM adjudication only for the ambiguous band.
                assigned = adjudicator(art, best_cluster.seed)
        if assigned and best_cluster is not None:
            headline_sim = cosine_similarity(
                lexical_vector(art.headline), lexical_vector(best_cluster.seed.headline)
            )
            best_cluster.articles.append(art)
            best_cluster.relations[art.url] = classify_relation(best_score, headline_sim)
            best_cluster.similarities[art.url] = round(best_score, 4)
        else:
            draft = ClusterDraft(articles=[art])
            draft.relations[art.url] = ClusterRelation.SAME_EVENT
            draft.similarities[art.url] = 1.0
            clusters.append(draft)

    return enforce_cluster_purity(clusters, pair_score)


# Below this mean pairwise similarity a multi-article cluster is a theme, not
# an event. Members whose average tie to the rest falls under it are split
# out; a cluster that stays diffuse is flagged heterogeneous.
PURITY_MIN_MEAN_SIMILARITY = 0.14
# A real single-event cluster rarely exceeds this many members (one story per
# paper plus a follow-up or two). Larger clusters are held to a graded,
# raised similarity floor: review #7 found 13 FT business shorts plus a WaPo
# piece fused into one 14-member "cluster" hovering just above the base
# floor — it ate FT's entire representation and produced an unverifiable
# mega-record. Graded (not a flat 2x) so a genuine five-paper mega-story
# with moderate cross-phrasing similarity is not shattered.
PURITY_LARGE_CLUSTER_SIZE = 6
PURITY_HUGE_CLUSTER_SIZE = 10


def _purity_floor(member_count: int, base: float) -> float:
    if member_count > PURITY_HUGE_CLUSTER_SIZE:
        return base * 2.0
    if member_count > PURITY_LARGE_CLUSTER_SIZE:
        return base * 1.5
    return base


def _recluster_members(
    cluster: ClusterDraft,
    pair_score: Callable[[RetrievedArticle, RetrievedArticle], float],
    floor: float,
) -> list[ClusterDraft]:
    """Regroup a large cluster's members with MEAN-linkage at ``floor``.

    Single-linkage built the blob by chaining; splitting it into singletons
    would also destroy the genuine same-event groups trapped inside (four
    copies of the Fed story belong together even when the blob around them
    does not). Mean-linkage cannot chain: an article joins a subgroup only
    when its average similarity to every member clears the floor. Coherent
    large clusters regroup into themselves, so applying this to every large
    cluster is safe.
    """
    groups: list[list[RetrievedArticle]] = []
    for art in cluster.articles:  # original order — deterministic
        best: list[RetrievedArticle] | None = None
        best_mean = 0.0
        for group in groups:
            mean = sum(pair_score(art, member) for member in group) / len(group)
            if mean >= floor and mean > best_mean:
                best, best_mean = group, mean
        if best is not None:
            best.append(art)
        else:
            groups.append([art])
    result = []
    for group in groups:
        draft = ClusterDraft(articles=group)
        for art in group:
            draft.relations[art.url] = cluster.relations.get(art.url, ClusterRelation.SAME_EVENT)
            draft.similarities[art.url] = cluster.similarities.get(art.url, 1.0)
        result.append(draft)
    return result


def enforce_cluster_purity(
    clusters: list[ClusterDraft],
    pair_score: Callable[[RetrievedArticle, RetrievedArticle], float],
    min_mean_similarity: float = PURITY_MIN_MEAN_SIMILARITY,
) -> list[ClusterDraft]:
    """One cluster = one underlying event, not a broad theme.

    Single-linkage chains distinct stories through intermediaries ("chips" →
    "AI" → "AI lawsuit"), and one synthesis over such a blob transfers facts
    between companies — the CXMT/Moonshot entity fusion (AI review, 07-28).
    Small clusters: members whose *average* similarity to the rest is below
    the floor are split into their own clusters; a cluster that stays
    diffuse is flagged heterogeneous. Large clusters (review #7: the
    FT-day-eating 14-member blob) are entirely regrouped with mean-linkage
    at a graded, raised floor — real sub-events survive as groups, filler
    becomes singletons, and nothing large can survive on chaining alone.
    """
    result: list[ClusterDraft] = []
    for cluster in clusters:
        if len(cluster.articles) < 3:
            result.append(cluster)
            continue
        if len(cluster.articles) > PURITY_LARGE_CLUSTER_SIZE:
            floor = _purity_floor(len(cluster.articles), min_mean_similarity)
            result.extend(_recluster_members(cluster, pair_score, floor))
            continue
        averages: dict[str, float] = {}
        for art in cluster.articles:
            others = [a for a in cluster.articles if a is not art]
            averages[art.url] = sum(pair_score(art, o) for o in others) / len(others)
        keep = [a for a in cluster.articles if averages[a.url] >= min_mean_similarity]
        split = [a for a in cluster.articles if averages[a.url] < min_mean_similarity]
        if not keep:  # nothing coheres: keep together but say so honestly
            cluster.heterogeneous = True
            result.append(cluster)
            continue
        if split:
            retained = ClusterDraft(articles=keep)
            for art in keep:
                retained.relations[art.url] = cluster.relations.get(
                    art.url, ClusterRelation.SAME_EVENT
                )
                retained.similarities[art.url] = cluster.similarities.get(art.url, 0.0)
            result.append(retained)
            for art in split:
                single = ClusterDraft(articles=[art])
                single.relations[art.url] = ClusterRelation.SAME_EVENT
                single.similarities[art.url] = 1.0
                result.append(single)
        else:
            result.append(cluster)
    return result
