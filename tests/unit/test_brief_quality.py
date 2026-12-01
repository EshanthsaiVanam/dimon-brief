"""Brief-quality regressions from the first live brief (2026-07-27).

The first end-to-end brief ran to 11,100 words: it covered all 63 clusters,
repeated the top stories in the category sections, rendered duplicate source
links, truncated sentences at abbreviations, and titled four articles
"Factiva". These tests pin the fixes.
"""

from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime

from app.briefing.composer import (
    BriefContext,
    ClusterBundle,
    SourceHealth,
    compose_brief,
    first_sentence,
)
from app.clustering.cluster import ClusterDraft, cluster_articles
from app.domain.enums import AuthStatus, ExtractionStatus
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    RankingSignals,
    RetrievedArticle,
    SourceResult,
)
from app.ranking.scorer import compute_signals, importance_score

NOW = datetime(2026, 7, 27, 8, 0, tzinfo=UTC)


def make_article(source: str, headline: str, url_suffix: str = "0") -> RetrievedArticle:
    url = f"https://{source}.example/story-{url_suffix.replace(' ', '-').lower()}"
    return RetrievedArticle(
        source_name=source,
        headline=headline,
        url=url,
        canonical_url=url,
        body_text="Body text for the story goes on. " * 30,
        published_at=NOW,
        prominence_score=0.8,
        word_count=180,
        extraction_status=ExtractionStatus.EXTRACTED,
    )


def make_bundle(
    headline: str,
    sources: list[str] | None = None,
    score: float = 5.0,
) -> ClusterBundle:
    draft = ClusterDraft()
    summaries = {}
    for i, source in enumerate(sources or ["wsj"]):
        art = make_article(source, f"{headline} ({source} {i})", url_suffix=f"{headline}-{i}")
        draft.articles.append(art)
        draft.similarities[art.url] = 0.9
        summaries[art.url] = ArticleSummaryModel(
            one_sentence_summary=f"Summary of {headline}.",
            why_it_matters="It matters for markets.",
        )
    synthesis = ClusterSynthesisModel(
        neutral_headline=headline,
        what_happened=f"{headline} happened today. Officials responded quickly.",
        why_it_matters="It has broad market implications. Analysts are watching closely.",
        whats_new="A new development emerged.",
        publications_covering=sources or ["wsj"],
    )
    return ClusterBundle(
        cluster=draft,
        synthesis=synthesis,
        signals=RankingSignals(economic_significance=0.8),
        score=score,
        summaries=summaries,
    )


def make_context(bundles: list[ClusterBundle], **overrides) -> BriefContext:
    sources = ["ny_post", "washington_post", "ny_times", "wsj", "financial_times"]
    health = [
        SourceHealth(source_name=s, ok=True, auth_status=AuthStatus.AUTHENTICATED, reviewed_count=5)
        for s in sources
    ]
    defaults = {
        "briefing_date": NOW,
        "bundles": bundles,
        "source_health": health,
        "articles_reviewed": sum(len(b.cluster.articles) for b in bundles),
    }
    defaults.update(overrides)
    return BriefContext(**defaults)


class TestFirstSentence:
    def test_plain_sentence(self):
        assert first_sentence("One thing happened. Then another.") == "One thing happened"

    def test_abbreviation_does_not_end_the_sentence(self):
        text = "The pause affects the safety of U.S. forces in the region. More follows."
        assert first_sentence(text) == "The pause affects the safety of U.S. forces in the region"

    def test_single_initial_does_not_end_the_sentence(self):
        text = "A ruling by Judge Amy B. Jackson surprised the parties. Appeals are expected."
        assert "surprised the parties" in first_sentence(text)

    def test_no_boundary_returns_whole_text(self):
        assert first_sentence("No boundary here") == "No boundary here"

    def test_empty(self):
        assert first_sentence("") == ""


class TestCitationDeduplication:
    def test_same_publication_linked_once(self):
        bundle = make_bundle("Two FT Articles", sources=["financial_times", "financial_times"])
        ctx = make_context([bundle])
        markdown, *_ = compose_brief(ctx)
        assert "Financial Times · Financial Times" not in markdown

    def test_different_publications_all_linked(self):
        bundle = make_bundle("Cross Coverage", sources=["wsj", "financial_times"])
        ctx = make_context([bundle])
        markdown, *_ = compose_brief(ctx)
        assert "[Wall Street Journal]" in markdown
        assert "[Financial Times]" in markdown


class TestBudgets:
    def test_sixty_second_brief_capped_at_five(self):
        bundles = [make_bundle(f"Distinct Story Number {i}") for i in range(10)]
        _, exec_summary, *_ = compose_brief(make_context(bundles))
        assert exec_summary.count("\n- ") + 1 == 5

    def test_cluster_budget_limits_coverage(self):
        bundles = [make_bundle(f"Distinct Story Number {i}") for i in range(20)]
        ctx = make_context(bundles, max_story_clusters=12)
        markdown, *_ = compose_brief(ctx)
        assert "Distinct Story Number 19" not in markdown
        assert "12 covered" in markdown

    def test_clusters_identified_reported_honestly(self):
        bundles = [make_bundle(f"Distinct Story Number {i}") for i in range(3)]
        ctx = make_context(bundles, max_story_clusters=12, clusters_identified=63)
        markdown, *_ = compose_brief(ctx)
        assert "of 63 identified" in markdown

    def test_top_five_not_repeated_in_category_sections(self):
        """The first live brief summarized the top stories twice in full."""
        bundles = [make_bundle(f"Distinct Story Number {i}") for i in range(10)]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        for i in range(5):
            headline = f"Distinct Story Number {i}"
            # Once in Five Things (bolded numbered entry), never as a
            # category-section block heading.
            assert f"### {headline}" not in markdown
            assert f". {headline}**" in markdown or f"{i + 1}. {headline}" in markdown
        # Stories past the top five do appear as category blocks.
        assert any(f"### Distinct Story Number {i}" in markdown for i in range(5, 10))


class TestSourceRepresentationHonesty:
    """Review #7: SOURCE HEALTH said 'Financial Times: OK — 13 articles
    reviewed' over a brief containing zero FT citations."""

    def test_unrepresented_source_footer_line(self):
        ctx = make_context([make_bundle("A Story", sources=["wsj"])])
        for h in ctx.source_health:
            if h.source_name == "financial_times":
                h.represented_in_covered = False
        markdown, *_ = compose_brief(ctx)
        assert (
            "**Financial Times**: processed — 5 articles reviewed, "
            "but not represented in today's brief." in markdown
        )
        assert "**Financial Times**: OK" not in markdown

    def test_representation_blockers_fire_for_uncovered_healthy_source(self):
        from app.pipeline import _representation_blockers

        results = [
            SourceResult(source_name="financial_times", ok=True),
            SourceResult(source_name="wsj", ok=True),
            SourceResult(source_name="ny_post", ok=False),
        ]
        blockers = _representation_blockers(
            results,
            Counter({"financial_times": 13, "wsj": 9, "ny_post": 4}),
            covered_sources={"wsj"},
            settings=_gate_settings(),
        )
        assert blockers == [
            "financial_times: healthy source (13 corpus articles) has zero covered clusters"
        ]

    def test_representation_blockers_silent_below_minimum_or_covered(self):
        from app.pipeline import _representation_blockers

        results = [
            SourceResult(source_name="financial_times", ok=True),
            SourceResult(source_name="wsj", ok=True),
        ]
        blockers = _representation_blockers(
            results,
            Counter({"financial_times": 2, "wsj": 9}),
            covered_sources={"wsj"},
            settings=_gate_settings(),
        )
        assert blockers == []  # 2 articles is below the 3-article minimum


def _gate_settings():
    from app.config import Settings

    return Settings(_env_file=None, publish_min_articles_per_source=3)


class TestSourceParticipationGate:
    """2026-08-04: an expired Factiva session took out four of five papers
    and the brief PUBLISHED with 'No blockers' on one paper's four
    articles. Failed sources stay individually non-blocking (disclosed) —
    but a five-paper brief reduced to one must not publish silently."""

    def _blockers(self, ok_flags: dict[str, bool], minimum: int = 3):
        from app.config import Settings
        from app.pipeline import _source_participation_blockers

        results = [SourceResult(source_name=name, ok=ok) for name, ok in ok_flags.items()]
        settings = Settings(_env_file=None, publish_min_sources=minimum)
        return _source_participation_blockers(results, settings)

    def test_the_outage_shape_blocks(self):
        blockers = self._blockers(
            {
                "ny_post": True,
                "wsj": False,
                "ny_times": False,
                "washington_post": False,
                "financial_times": False,
            }
        )
        assert len(blockers) == 1
        assert "only 1 of 5 sources delivered" in blockers[0]
        assert "financial_times" in blockers[0] and "wsj" in blockers[0]

    def test_all_five_publishes(self):
        assert self._blockers(dict.fromkeys(("a", "b", "c", "d", "e"), True)) == []

    def test_one_paper_down_still_publishes(self):
        """The core promise stays: a single source failing never stops the
        morning — it is disclosed, not blocked."""
        assert self._blockers({"a": True, "b": True, "c": True, "d": True, "e": False}) == []

    def test_exactly_at_the_minimum_publishes(self):
        assert self._blockers({"a": True, "b": True, "c": True, "d": False}) == []

    def test_below_the_minimum_blocks(self):
        assert self._blockers({"a": True, "b": True, "c": False, "d": False}) != []

    def test_knob_at_zero_disables_the_gate(self):
        assert self._blockers({"a": True, "b": False, "c": False}, minimum=0) == []

    def test_no_results_is_not_a_blocker_here(self):
        assert self._blockers({}) == []


class TestLowVolumeTiers:
    """Review round 8: 0-1 same-day articles block, exactly 2 publish as
    DEGRADED only when ingestion diagnostics verifiably resolved, 3+ is
    OK — counted on the post-filter corpus so fresh and regen agree."""

    def _blockers(self, counts, factiva=None, sources=("washington_post",)):
        from app.pipeline import _low_volume_blockers

        results = [SourceResult(source_name=s, ok=True) for s in sources]
        return _low_volume_blockers(results, Counter(counts), factiva, _gate_settings())

    def _clean_edition(self, key="wapo"):
        return {"editions": [{"publication_key": key, "sections_missing": [], "safe_error": ""}]}

    def test_one_article_blocks_unconditionally(self):
        blockers = self._blockers({"washington_post": 1}, self._clean_edition())
        assert blockers == ["washington_post: only 1 same-day article(s) in the corpus (minimum 2)"]

    def test_two_articles_publish_when_diagnostics_clean(self):
        assert self._blockers({"washington_post": 2}, self._clean_edition()) == []

    def test_two_articles_block_on_missing_section(self):
        factiva = {
            "editions": [
                {"publication_key": "wapo", "sections_missing": ["World"], "safe_error": ""}
            ]
        }
        blockers = self._blockers({"washington_post": 2}, factiva)
        assert len(blockers) == 1
        assert "missing sections: World" in blockers[0]

    def test_two_articles_block_when_diagnostics_unavailable(self):
        # Regenerated runs carry no edition stats: 'resolved successfully'
        # must be provable, not assumed.
        blockers = self._blockers({"washington_post": 2}, factiva=None)
        assert len(blockers) == 1
        assert "diagnostics unavailable" in blockers[0]

    def test_three_articles_ok_even_with_section_failure(self):
        factiva = {
            "editions": [
                {"publication_key": "wapo", "sections_missing": ["World"], "safe_error": ""}
            ]
        }
        assert self._blockers({"washington_post": 3}, factiva) == []

    def test_rss_source_publishes_degraded_when_collector_clean(self):
        assert self._blockers({"ny_post": 2}, factiva=None, sources=("ny_post",)) == []

    def test_low_volume_footer_label(self):
        ctx = make_context([make_bundle("A Story", sources=["washington_post"])])
        for h in ctx.source_health:
            if h.source_name == "washington_post":
                h.reviewed_count = 2
                h.low_volume = True
        markdown, *_ = compose_brief(ctx)
        assert "**Washington Post**: DEGRADED (low volume) — 2 articles reviewed." in markdown
        assert "**Washington Post**: OK" not in markdown


class TestOffTopicPenalty:
    def _cluster(self, text: str) -> ClusterDraft:
        draft = ClusterDraft()
        art = make_article("ny_post", text, url_suffix=text[:12])
        art.body_text = f"{text}. " * 40
        draft.articles.append(art)
        draft.similarities[art.url] = 1.0
        return draft

    def test_sports_story_scores_below_markets_story(self):
        sports = self._cluster("Yankees quarterback touchdown playoffs stadium win")
        markets = self._cluster("Fed holds interest rates steady as inflation cools")
        sports_score = importance_score(compute_signals(sports, now=NOW))
        markets_score = importance_score(compute_signals(markets, now=NOW))
        assert sports_score < markets_score

    def test_off_topic_signal_set(self):
        sports = self._cluster("Yankees playoffs touchdown at the stadium")
        signals = compute_signals(sports, now=NOW)
        assert signals.off_topic_penalty > 0

    def test_finance_story_unpenalized(self):
        markets = self._cluster("Fed holds interest rates steady as inflation cools")
        assert compute_signals(markets, now=NOW).off_topic_penalty == 0


class TestClusterPurity:
    """One cluster = one event. Single-linkage chained the chip IPO, an AI
    lawsuit, and a White House accusation into one blob, and the synthesis
    transferred an accusation between companies (AI review, 07-28)."""

    def _art(self, source: str, topic: str, suffix: str) -> RetrievedArticle:
        art = make_article(source, f"{topic} story {suffix}", url_suffix=f"{topic}-{suffix}")
        art.body_text = f"{topic} entity detail development report. " * 40
        return art

    def test_outlier_split_from_theme_blob(self):
        from app.clustering.cluster import ClusterDraft, enforce_cluster_purity

        alpha1 = self._art("wsj", "Alpine Bank merger agreement", "one")
        alpha2 = self._art("ny_times", "Alpine Bank merger agreement", "two")
        outlier = self._art("ny_post", "Karaoke championship results", "three")
        blob = ClusterDraft(articles=[alpha1, alpha2, outlier])

        def score(a, b):
            both_alpine = ("Alpine" in a.headline) and ("Alpine" in b.headline)
            return 0.6 if both_alpine else 0.02

        result = enforce_cluster_purity([blob], score, min_mean_similarity=0.14)
        sizes = sorted(len(c.articles) for c in result)
        assert sizes == [1, 2]
        assert not any(c.heterogeneous for c in result)

    def test_fully_diffuse_cluster_flagged(self):
        from app.clustering.cluster import ClusterDraft, enforce_cluster_purity

        arts = [self._art("wsj", f"Topic{i}", str(i)) for i in range(3)]
        blob = ClusterDraft(articles=arts)
        result = enforce_cluster_purity([blob], lambda a, b: 0.01, min_mean_similarity=0.14)
        assert len(result) == 1
        assert result[0].heterogeneous

    def test_small_and_tight_clusters_untouched(self):
        from app.clustering.cluster import ClusterDraft, enforce_cluster_purity

        pair = ClusterDraft(articles=[self._art("wsj", "One", "a"), self._art("ft", "One", "b")])
        result = enforce_cluster_purity([pair], lambda a, b: 0.01, min_mean_similarity=0.14)
        assert len(result) == 1 and len(result[0].articles) == 2

    def test_large_blob_without_cohesion_splits_to_singletons(self):
        # Review #7: 14 FT/WaPo business shorts fused at mean similarity just
        # above the base floor. Under the raised large-cluster floor nothing
        # coheres — every member becomes its own cluster, none is flagged.
        from app.clustering.cluster import ClusterDraft, enforce_cluster_purity

        arts = [self._art("financial_times", f"Company{i} results", str(i)) for i in range(14)]
        blob = ClusterDraft(articles=arts)
        result = enforce_cluster_purity([blob], lambda a, b: 0.16, min_mean_similarity=0.14)
        assert len(result) == 14
        assert all(len(c.articles) == 1 for c in result)
        assert not any(c.heterogeneous for c in result)

    def test_large_cohesive_cluster_survives_raised_floor(self):
        # A genuine multi-paper mega-story (high pairwise similarity) must
        # not be shattered by the graded floor.
        from app.clustering.cluster import ClusterDraft, enforce_cluster_purity

        arts = [self._art("wsj", "Chip IPO surge", str(i)) for i in range(8)]
        cluster = ClusterDraft(articles=arts)
        result = enforce_cluster_purity([cluster], lambda a, b: 0.35, min_mean_similarity=0.14)
        assert len(result) == 1
        assert len(result[0].articles) == 8
        assert not result[0].heterogeneous

    def test_large_blob_recovers_genuine_sub_events(self):
        # A chained blob containing two real stories must regroup into those
        # stories, not shatter into singletons (mean-linkage regrouping).
        from app.clustering.cluster import ClusterDraft, enforce_cluster_purity

        fed = [self._art("wsj", "Fed rate decision", str(i)) for i in range(4)]
        merger = [self._art("ny_times", "Bank merger agreement", f"m{i}") for i in range(4)]
        blob = ClusterDraft(articles=fed + merger)

        def score(a, b):
            same_story = a.headline.split()[0] == b.headline.split()[0]
            return 0.4 if same_story else 0.16  # 0.16 = the chaining glue

        result = enforce_cluster_purity([blob], score, min_mean_similarity=0.14)
        sizes = sorted(len(c.articles) for c in result)
        assert sizes == [4, 4]
        assert not any(c.heterogeneous for c in result)

    def test_large_cluster_partial_split_uses_raised_floor(self):
        # 0.16 clears the base floor but not the >6-member floor (0.21): the
        # loosely attached members split out, the tight core stays.
        from app.clustering.cluster import ClusterDraft, enforce_cluster_purity

        core = [self._art("wsj", "Chip IPO surge", str(i)) for i in range(4)]
        loose = [self._art("financial_times", f"Company{i} results", f"l{i}") for i in range(4)]
        cluster = ClusterDraft(articles=core + loose)

        def score(a, b):
            both_core = ("Chip" in a.headline) and ("Chip" in b.headline)
            return 0.5 if both_core else 0.16

        result = enforce_cluster_purity([cluster], score, min_mean_similarity=0.14)
        sizes = sorted(len(c.articles) for c in result)
        assert sizes == [1, 1, 1, 1, 4]
        assert not any(c.heterogeneous for c in result)


class TestCanonicalTitle:
    """Review #7: a cluster's canonical title was literally 'Factiva' — a
    page-title-tainted article was also the most prominent member."""

    def _art(self, headline: str, prominence: float) -> RetrievedArticle:
        art = make_article("financial_times", headline, url_suffix=headline[:20])
        art.prominence_score = prominence
        return art

    def test_junk_headline_never_names_cluster(self):
        from app.clustering.cluster import ClusterDraft

        cluster = ClusterDraft(
            articles=[
                self._art("Factiva", 1.0),
                self._art("UK banks dispute capital assessment", 0.5),
            ]
        )
        assert cluster.canonical_title == "UK banks dispute capital assessment"

    def test_short_stub_headline_skipped(self):
        from app.clustering.cluster import ClusterDraft

        cluster = ClusterDraft(
            articles=[
                self._art("Markets update", 1.0),
                self._art("LVMH returns to growth on Asian demand", 0.4),
            ]
        )
        assert cluster.canonical_title == "LVMH returns to growth on Asian demand"

    def test_all_junk_falls_back_to_most_prominent(self):
        from app.clustering.cluster import ClusterDraft

        cluster = ClusterDraft(articles=[self._art("Factiva", 0.9), self._art("Dow Jones", 0.5)])
        assert cluster.canonical_title == "Factiva"


class TestRepresentationFloor:
    def _ranked(self, source_lists):
        from app.clustering.cluster import ClusterDraft

        ranked = []
        for i, sources in enumerate(source_lists):
            draft = ClusterDraft(
                articles=[make_article(s, f"Story {i} {s}", f"{i}-{s}") for s in sources]
            )
            ranked.append((draft, RankingSignals(), float(len(source_lists) - i)))
        return ranked

    def test_missing_source_promoted(self):
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj"], ["wsj"], ["ft"], ["ny_times"]])
        chosen = covered_cluster_indices(ranked, budget=2, min_per_source=1)
        assert 3 in chosen  # ny_times promoted past the budget
        assert 2 in chosen  # ft promoted too
        assert chosen == sorted(chosen)

    def test_no_promotion_when_all_represented(self):
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj", "ft"], ["ny_times"]])
        assert covered_cluster_indices(ranked, budget=2, min_per_source=1) == [0, 1]

    def test_floor_disabled(self):
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj"], ["ft"], ["ny_times"]])
        assert covered_cluster_indices(ranked, budget=1, min_per_source=0) == [0]

    def test_floor_skips_off_topic_cluster_for_cleaner_one(self):
        # Review #5: the floor promoted a sports obituary as NY Post's second
        # cluster. Off-topic-penalized clusters are never floor-promoted; the
        # next clean cluster is, even when ranked below the penalized one.
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj"], ["wsj"], ["ny_post"], ["ny_post"]])
        obituary = ranked[2]
        ranked[2] = (obituary[0], RankingSignals(off_topic_penalty=0.33), obituary[2])
        chosen = covered_cluster_indices(ranked, budget=2, min_per_source=1)
        assert 3 in chosen  # the clean ny_post cluster
        assert 2 not in chosen  # never the penalized one

    def test_floor_leaves_source_unrepresented_over_off_topic_filler(self):
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj"], ["wsj"], ["ny_post"]])
        filler = ranked[2]
        ranked[2] = (filler[0], RankingSignals(off_topic_penalty=0.33), filler[2])
        chosen = covered_cluster_indices(ranked, budget=2, min_per_source=1)
        assert chosen == [0, 1]  # honest gap beats an obituary

    def test_floor_skips_opinion_only_cluster_for_reported_one(self):
        # Review #7: an opinion column held a scarce covered slot. The floor
        # prefers the source's reported cluster even when ranked lower.
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj"], ["wsj"], ["ny_post"], ["ny_post"]])
        opinion = ranked[2]
        ranked[2] = (opinion[0], RankingSignals(opinion_penalty=1.0), opinion[2])
        chosen = covered_cluster_indices(ranked, budget=2, min_per_source=1)
        assert 3 in chosen  # the reported ny_post cluster
        assert 2 not in chosen  # never the opinion-only one

    def test_floor_falls_back_to_opinion_when_source_has_nothing_else(self):
        # A source whose whole day is opinion is still represented — its
        # best opinion cluster beats silent absence (which would trip the
        # representation blocker daily).
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj"], ["wsj"], ["ny_post"]])
        opinion = ranked[2]
        ranked[2] = (opinion[0], RankingSignals(opinion_penalty=1.0), opinion[2])
        chosen = covered_cluster_indices(ranked, budget=2, min_per_source=1)
        assert 2 in chosen

    def test_floor_never_falls_back_to_opinion_and_off_topic(self):
        from app.ranking.scorer import covered_cluster_indices

        ranked = self._ranked([["wsj"], ["wsj"], ["ny_post"]])
        both = ranked[2]
        ranked[2] = (
            both[0],
            RankingSignals(opinion_penalty=1.0, off_topic_penalty=0.33),
            both[2],
        )
        chosen = covered_cluster_indices(ranked, budget=2, min_per_source=1)
        assert chosen == [0, 1]


class TestLatestEditionFilter:
    """Stale-edition carryover: a July-27 story ran in the July-28 brief as
    the day's news (AI review #4)."""

    def _dated(self, source: str, day: int, suffix: str) -> RetrievedArticle:
        """A PRINT-edition article — the kind the edition rule is built for."""
        art = make_article(source, f"Story {suffix}", suffix)
        art.published_at = datetime(2026, 7, day, 8, 0, tzinfo=UTC)
        art.discovery_method = "factiva"
        return art

    def test_older_editions_dropped_per_source(self):
        from app.pipeline import filter_to_latest_editions

        arts = [
            self._dated("wsj", 28, "a"),
            self._dated("wsj", 27, "b"),  # stale
            self._dated("ny_times", 27, "c"),  # NYT's newest IS the 27th
            self._dated("washington_post", 26, "d"),  # stale
            self._dated("washington_post", 28, "e"),
        ]
        kept = filter_to_latest_editions(arts)
        headlines = {a.headline for a in kept}
        assert headlines == {"Story a", "Story c", "Story e"}

    def test_undated_articles_kept(self):
        from app.pipeline import filter_to_latest_editions

        dated = self._dated("wsj", 28, "a")
        undated = make_article("wsj", "Story undated", "u")
        undated.published_at = None
        kept = filter_to_latest_editions([dated, undated])
        assert len(kept) == 2


class TestRollingFeedRecency:
    """A rolling RSS feed has no edition, and the edition rule guts one.

    Live 2026-08-12: NY Post delivered ten articles, six of them published
    12:30-18:32 the previous afternoon — the same news cycle the morning's
    print editions were covering. One overnight item made "today" the newest
    calendar day, so the edition rule dropped all six and left NY Post with
    four; on 08-09 and 08-11 the same mechanism left it with ONE and drafted
    the brief on the min-articles gate.
    """

    def _rss(self, when: datetime, suffix: str) -> RetrievedArticle:
        art = make_article("ny_post", f"Story {suffix}", suffix)
        art.published_at = when
        art.discovery_method = "rss"
        return art

    def test_previous_evening_survives_a_morning_run(self):
        from app.pipeline import filter_to_latest_editions

        # The real 08-12 shape: an overnight item plus the previous evening.
        arts = [
            self._rss(datetime(2026, 8, 11, 17, 30, tzinfo=UTC), "evening1"),
            self._rss(datetime(2026, 8, 11, 20, 51, tzinfo=UTC), "evening2"),
            self._rss(datetime(2026, 8, 11, 23, 32, tzinfo=UTC), "latenight"),
            self._rss(datetime(2026, 8, 12, 7, 26, tzinfo=UTC), "overnight"),
            self._rss(datetime(2026, 8, 12, 11, 28, tzinfo=UTC), "morning"),
        ]
        kept = filter_to_latest_editions(arts)
        assert len(kept) == 5, "the previous evening is the morning brief's news"

    def test_genuinely_stale_rolling_items_still_dropped(self):
        from app.pipeline import filter_to_latest_editions

        arts = [
            self._rss(datetime(2026, 8, 12, 11, 0, tzinfo=UTC), "fresh"),
            self._rss(datetime(2026, 8, 9, 11, 0, tzinfo=UTC), "threedaysold"),
        ]
        kept = filter_to_latest_editions(arts)
        assert {a.headline for a in kept} == {"Story fresh"}

    def test_print_and_rolling_sources_judged_separately(self):
        """The two rules coexist in one corpus — the print source must not
        inherit the window, nor the feed the edition rule."""
        from app.pipeline import filter_to_latest_editions

        wsj_new = make_article("wsj", "WSJ today", "w1")
        wsj_new.published_at = datetime(2026, 8, 12, 6, 0, tzinfo=UTC)
        wsj_new.discovery_method = "factiva"
        wsj_old = make_article("wsj", "WSJ yesterday", "w2")
        # Only 22h older, but a different EDITION: still stale for print.
        wsj_old.published_at = datetime(2026, 8, 11, 8, 0, tzinfo=UTC)
        wsj_old.discovery_method = "factiva"

        post_evening = self._rss(datetime(2026, 8, 11, 20, 0, tzinfo=UTC), "postpm")
        post_morning = self._rss(datetime(2026, 8, 12, 11, 0, tzinfo=UTC), "postam")

        kept = {
            a.headline
            for a in filter_to_latest_editions([wsj_new, wsj_old, post_evening, post_morning])
        }
        assert kept == {"WSJ today", "Story postpm", "Story postam"}

    def test_naive_timestamps_do_not_raise(self):
        from app.pipeline import filter_to_latest_editions

        naive = make_article("ny_post", "Naive", "n")
        naive.published_at = datetime(2026, 8, 12, 11, 0)
        aware = self._rss(datetime(2026, 8, 12, 12, 0, tzinfo=UTC), "aware")
        assert len(filter_to_latest_editions([naive, aware])) == 2


class TestOffTopicPreFilter:
    def test_shopping_story_dropped(self):
        from app.ranking.scorer import is_off_topic_article

        assert is_off_topic_article(
            "Best Prime Day shopping gifts for skincare fans",
            "Our shopping editors picked coupon deals and skincare gifts. " * 10,
        )

    def test_market_relevant_story_survives_off_topic_tokens(self):
        from app.ranking.scorer import is_off_topic_article

        assert not is_off_topic_article(
            "Stadium financing bond deal strains city budget",
            "The stadium bond issuance raised debt concerns for the market. " * 10,
        )

    def test_finance_story_untouched(self):
        from app.ranking.scorer import is_off_topic_article

        assert not is_off_topic_article(
            "Fed holds rates steady",
            "The Federal Reserve held its benchmark rate. " * 10,
        )

    def test_sports_obituary_dropped(self):
        # Review #5: this exact phrasing pattern reached the published brief —
        # no single off-topic token, but "cause of death" and "Pro Bowl"
        # phrases plus position vocabulary give it away.
        from app.ranking.scorer import is_off_topic_article

        assert is_off_topic_article(
            "Rams legend LeRoy Irvin's cause of death revealed",
            "The retired cornerback, a two-time Pro Bowl selection who played "
            "ten seasons, died at 68. His death certificate lists respiratory "
            "failure. He recorded 34 interceptions and made two Pro Bowls. " * 5,
        )

    def test_punctuated_tokens_still_match(self):
        # "playoffs." with trailing punctuation defeated whitespace-split
        # token matching.
        from app.ranking.scorer import is_off_topic_article

        assert is_off_topic_article(
            "Star benched before the playoffs.",
            "Fans filled the stadium, and the playoffs, they said, felt closer. "
            "A celebration followed the touchdown, and the quarterback spoke. " * 5,
        )

    def test_disaster_news_with_shopping_mall_survives(self):
        # Live false positive (2026-07-29): a deadly Japan earthquake story
        # was dropped because its body said "shopping mall" and no
        # substantive bucket recognized Japan or earthquakes.
        from app.ranking.scorer import is_off_topic_article

        assert not is_off_topic_article(
            "Rescuers haul survivors from wrecked Japanese mall after deadly earthquake",
            "The earthquake struck near the coast, collapsing a shopping mall. "
            "Rescuers pulled survivors from the rubble as officials in Japan "
            "declared an emergency and the death toll rose. " * 5,
        )

    def test_shopping_guide_still_dropped(self):
        from app.ranking.scorer import is_off_topic_article

        assert is_off_topic_article(
            "Best Prime Day deals our shopping editors found",
            "Our shopping guide covers coupon codes, skincare gifts and "
            "bestsellers picked by our shopping editors this Prime Day. " * 5,
        )

    def test_state_funeral_coverage_survives(self):
        # Death-adjacent geopolitics must never be dropped: the substantive-
        # topic guard keeps anything with policy/international vocabulary.
        from app.ranking.scorer import is_off_topic_article

        assert not is_off_topic_article(
            "World leaders gather as president who died at the age of 89 is mourned",
            "The president, who passed away on Sunday, shaped sanctions policy "
            "and nuclear diplomacy; ministers and heads of state attended. " * 5,
        )


class TestSectionPriority:
    def test_front_page_outranks_inside_pages(self):
        front = make_article("wsj", "Major Front Page Development", "fp")
        front.section = "Front Page"
        inside = make_article("wsj", "Inside Style Feature", "style")
        inside.section = "Style"
        inside.prominence_score = 0.5
        fp_cluster = ClusterDraft(articles=[front])
        style_cluster = ClusterDraft(articles=[inside])
        fp = compute_signals(fp_cluster, now=NOW)
        st = compute_signals(style_cluster, now=NOW)
        assert fp.section_priority == 1.0
        assert st.section_priority < 0.5

    def test_business_section_weighted(self):
        art = make_article("ft", "Companies and Markets Story", "biz")
        art.section = "Companies & Markets"
        art.prominence_score = 0.5
        signals = compute_signals(ClusterDraft(articles=[art]), now=NOW)
        assert signals.section_priority == 0.7


class TestClusteringThresholds:
    def _pair(self) -> list[RetrievedArticle]:
        a = make_article("wsj", "Central Bank Holds Rates Steady Amid Inflation Fight", "a")
        b = make_article("ny_times", "Fed Keeps Interest Rates Unchanged as Inflation Cools", "b")
        shared = (
            "The Federal Reserve held its benchmark interest rate steady on Wednesday, "
            "citing progress on inflation while leaving the door open to future cuts. "
            "Chair remarks emphasized data dependence and labor market resilience. "
        )
        a.body_text = shared * 6
        b.body_text = shared * 6
        return [a, b]

    def test_lower_threshold_merges_more(self):
        articles = self._pair()
        strict = cluster_articles(articles, same_event_threshold=0.99)
        loose = cluster_articles(articles, same_event_threshold=0.05)
        assert len(strict) == 2
        assert len(loose) == 1
