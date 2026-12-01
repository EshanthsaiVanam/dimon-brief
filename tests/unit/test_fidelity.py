"""Synthesis fidelity: each cluster synthesis is checked against its own
member articles (synthetic text only — never real publisher copy).

Calibration rule under test throughout: stripping a true fact is far worse
than missing an invented one, so matching is lenient (unit/scale forms,
rounding, spelled-out numbers, punctuation) and removal needs full text.
"""

from __future__ import annotations

import dataclasses
import json

import pytest

from app.briefing.composer import ClusterBundle
from app.clustering.cluster import ClusterDraft
from app.database.engine import session_scope
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    KeyFact,
    RankingSignals,
    RetrievedArticle,
)
from app.llm.base import LLMProvider, TokenUsage
from app.quality.fidelity import (
    FidelityReport,
    apply_deterministic,
    check_bundle,
    run_fidelity,
    sanitize_synthesis,
    spot_check,
)

# Shares key words with the default headline ("synthetic", "event"): a body
# only counts as its article's full text when it is about that headline.
FILLER = (
    "Officials described the synthetic event as fluid and said further details would "
    "follow in the coming days as the review continues across several agencies. "
)
PLAIN_FACT = "Officials described the synthetic event as fluid."


def _body(*sentences: str) -> str:
    """Synthetic article text long enough to count as full text."""
    return " ".join(sentences) + " " + FILLER * 8


def _article(n: int, body: str, source: str = "wsj", headline: str = "") -> RetrievedArticle:
    return RetrievedArticle(
        source_name=source,
        headline=headline or f"Synthetic headline number {n} about the event",
        url=f"https://synthetic.example/{source}/{n}",
        canonical_url=f"https://synthetic.example/{source}/{n}",
        body_text=body,
    )


def _summary(*facts: str, sentence: str = "A synthetic summary.") -> ArticleSummaryModel:
    return ArticleSummaryModel(
        one_sentence_summary=sentence,
        key_facts=[KeyFact(fact=f) for f in facts],
    )


def _synthesis(**fields: object) -> ClusterSynthesisModel:
    base: dict[str, object] = {
        "neutral_headline": "Synthetic event",
        "what_happened": "Something happened.",
        "why_it_matters": "It matters.",
    }
    base.update(fields)
    return ClusterSynthesisModel(**base)  # type: ignore[arg-type]


def _bundle(
    articles: list[RetrievedArticle],
    synthesis: ClusterSynthesisModel,
    summaries: dict[str, ArticleSummaryModel] | None = None,
) -> ClusterBundle:
    cluster = ClusterDraft(articles=articles, similarities={a.url: 1.0 for a in articles})
    return ClusterBundle(
        cluster=cluster,
        synthesis=synthesis,
        signals=RankingSignals(),
        score=1.0,
        summaries=summaries or {},
    )


def _flags(bundle: ClusterBundle):
    return check_bundle(bundle)[1].flags


# --- Deterministic: figures --------------------------------------------------


class TestFigures:
    def test_figures_in_other_forms_pass(self):
        body = _body(
            "Russia shipped 4.6 million barrels of diesel, 40 percent less than a year earlier.",
            "The board approved a $2.4 billion budget and cut 1,300 jobs.",
        )
        syn = _synthesis(
            what_happened="Russia shipped 4.6mn barrels, down 40%.",
            whats_new="A $2.4bn budget cut 1300 jobs.",
        )
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_scale_conversions_pass(self):
        body = _body(
            "The plan costs $2,400 million over a decade.",
            "About 4,600,000 households were affected.",
            "The Fed cut rates by 25 basis points.",
        )
        syn = _synthesis(
            what_happened="The plan costs $2.4 billion; 4.6 million households were hit.",
            why_it_matters="A 0.25% cut eases conditions.",
        )
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_rounded_figures_pass(self):
        body = _body("Revenue reached $2.37 billion and the firm employs 1,612 workers.")
        syn = _synthesis(what_happened="Revenue hit $2.4 billion; about 1,600 workers.")
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_spelled_out_numbers_pass(self):
        body = _body("Twelve people were hurt and two million residents lost power.")
        syn = _synthesis(what_happened="12 people were hurt and 2 million lost power.")
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_dates_years_times_and_small_counts_are_not_figures(self):
        body = _body("The meeting ended.")
        syn = _synthesis(
            what_happened=(
                "On Sept. 30, 2026, three banks met at 10:30 a.m. (published "
                "2026-09-30) and 4 more joined; the Boeing 737 flew."
            )
        )
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_invented_figure_is_flagged_with_its_field(self):
        body = _body("Sales rose 4% in the quarter.")
        syn = _synthesis(why_it_matters="Sales rose 87.3% in the quarter.")
        flags = _flags(_bundle([_article(1, body)], syn))
        assert len(flags) == 1
        assert flags[0].field == "why_it_matters"
        assert flags[0].kind == "figure"
        assert "87.3%" in flags[0].item

    def test_wrong_scale_is_flagged(self):
        body = _body("The fine was $4.6 million.")
        syn = _synthesis(what_happened="The fine was $460 billion.")
        assert [f.kind for f in _flags(_bundle([_article(1, body)], syn))] == ["figure"]

    def test_figure_in_any_member_article_or_headline_passes(self):
        a1 = _article(1, _body("Nothing numeric here."))
        a2 = _article(2, _body("Shares fell 13.5% on the news."), source="ft")
        a3 = _article(3, _body("Plain text."), source="ny_post", headline="Deal worth $77 billion")
        syn = _synthesis(what_happened="Shares fell 13.5% after the $77bn deal.")
        assert _flags(_bundle([a1, a2, a3], syn)) == ()


# --- Deterministic: quotations and stock phrases ------------------------------


class TestQuotes:
    def test_quote_matches_regardless_of_punctuation_and_case(self):
        body = _body('The chair said, "We will not back down, ever." Others agreed.')
        syn = _synthesis(what_happened='The chair said "we will not back down ever".')
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_elided_quote_matches_by_fragment(self):
        body = _body('He said "the economy is strong and getting stronger by the week".')
        syn = _synthesis(what_happened='He said "the economy is strong … stronger by the week".')
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_invented_quote_is_flagged(self):
        body = _body("The minister spoke briefly.")
        syn = _synthesis(unique_facts=['The minister said "this ends today for everyone".'])
        flags = _flags(_bundle([_article(1, body)], syn))
        assert [(f.field, f.kind) for f in flags] == [("unique_facts[0]", "quotation")]

    def test_short_quotes_are_ignored(self):
        body = _body("The plan advanced.")
        syn = _synthesis(what_happened='Critics called it a "foiled attack".')
        assert _flags(_bundle([_article(1, body)], syn)) == ()

    def test_stock_phrase_equivalents_pass_and_invented_one_flags(self):
        body = _body("The bank did not respond to a request for comment.")
        ok = _synthesis(what_happened="The bank did not respond to requests for comment.")
        assert _flags(_bundle([_article(1, body)], ok)) == ()
        bad = _synthesis(what_happened="The regulator declined to comment.")
        assert [f.kind for f in _flags(_bundle([_article(1, body)], bad))] == ["phrase"]


# --- Evidence: summaries fallback ------------------------------------------------


class TestEvidence:
    def test_empty_body_falls_back_to_summaries(self):
        art = _article(1, "")
        summaries = {art.url: _summary("The deal was worth $3.1 billion.")}
        ok = _synthesis(what_happened="A $3.1 billion deal.")
        _, result = check_bundle(_bundle([art], ok, summaries))
        assert result.flags == ()
        assert result.evidence == "summaries"

        bad = _synthesis(what_happened="A $9.9 billion deal.")
        _, result = check_bundle(_bundle([art], bad, summaries))
        assert [f.item for f in result.flags] == ["$9.9 billion"]

    def test_mixed_evidence_level(self):
        a1 = _article(1, _body("Full text."))
        a2 = _article(2, "", source="ft")
        _, result = check_bundle(_bundle([a1, a2], _synthesis()))
        assert result.evidence == "mixed"

    def test_figure_only_in_summary_is_marked_summary_drift(self):
        art = _article(1, _body("Profits rose sharply."))
        summaries = {art.url: _summary("Profits rose 31%.")}
        syn = _synthesis(unique_facts=["Profits rose 31%."])
        flags = _flags(_bundle([art], syn, summaries))
        assert len(flags) == 1
        assert flags[0].in_summaries is True


# --- Remediation ---------------------------------------------------------------


class TestRemediation:
    def test_sanitize_returns_copy_without_given_facts(self):
        syn = _synthesis(unique_facts=["a", "b", "c"])
        clean, removed = sanitize_synthesis(syn, [1])
        assert clean.unique_facts == ["a", "c"]
        assert removed == ("b",)
        assert syn.unique_facts == ["a", "b", "c"]  # original untouched
        assert clean is not syn

    def test_only_flagged_unique_facts_are_removed_and_prose_kept(self):
        body = _body("Exports rose 12.5% to $8 billion.")
        syn = _synthesis(
            what_happened="Exports rose 99.9% this year.",
            why_it_matters="Exports rose 12.5% to $8 billion.",
            unique_facts=[
                "Exports rose 12.5%.",
                "Exports reached $45.1 billion.",
                "Exports hit $8 billion.",
            ],
        )
        bundle = _bundle([_article(1, body)], syn)
        new_bundle, result = check_bundle(bundle)
        assert new_bundle.synthesis.unique_facts == [
            "Exports rose 12.5%.",
            "Exports hit $8 billion.",
        ]
        assert new_bundle.synthesis.what_happened == "Exports rose 99.9% this year."
        assert result.removed_facts == ("Exports reached $45.1 billion.",)
        assert {f.field for f in result.flags} == {"what_happened", "unique_facts[1]"}
        removed_flags = [f for f in result.flags if f.removed]
        assert [f.field for f in removed_flags] == ["unique_facts[1]"]
        # Immutable: the input bundle and its synthesis are unchanged.
        assert bundle.synthesis.unique_facts == syn.unique_facts
        assert len(syn.unique_facts) == 3

    def test_no_removal_without_full_text(self):
        art = _article(1, "")
        summaries = {art.url: _summary("Exports rose.")}
        syn = _synthesis(unique_facts=["Exports reached $45.1 billion."])
        new_bundle, result = check_bundle(_bundle([art], syn, summaries))
        assert len(result.flags) == 1
        assert result.removed_facts == ()
        assert new_bundle.synthesis.unique_facts == syn.unique_facts

    def test_short_teaser_body_is_not_full_text(self):
        art = _article(1, "A brief teaser with no figures.")
        syn = _synthesis(unique_facts=["Exports reached $45.1 billion."])
        new_bundle, result = check_bundle(_bundle([art], syn))
        assert result.evidence == "summaries"
        assert result.removed_facts == ()
        assert new_bundle.synthesis.unique_facts == syn.unique_facts

    def test_summary_drift_is_flagged_not_removed(self):
        art = _article(1, _body("Profits rose sharply."))
        summaries = {art.url: _summary("Profits rose 31%.")}
        syn = _synthesis(unique_facts=["Profits rose 31%."])
        new_bundle, result = check_bundle(_bundle([art], syn, summaries))
        assert result.removed_facts == ()
        assert new_bundle.synthesis.unique_facts == ["Profits rose 31%."]

    def test_mass_flagging_withholds_removal(self):
        # Most facts unsupported points at an evidence problem (wrong or
        # partial text), not at a synthesis that invented everything.
        body = _body("Nothing numeric at all.")
        facts = [f"Item {n} cost ${n}1.5 billion." for n in range(1, 6)]
        syn = _synthesis(unique_facts=facts)
        new_bundle, result = check_bundle(_bundle([_article(1, body)], syn))
        assert len(result.flags) == 5
        assert result.removal_withheld is True
        assert result.removed_facts == ()
        assert new_bundle.synthesis.unique_facts == facts

    def test_apply_never_drops_a_cluster(self):
        body = _body("Plain text.")
        facts = ["It cost $45.1 billion.", PLAIN_FACT]
        b1 = _bundle([_article(1, body)], _synthesis(unique_facts=facts))
        b2 = _bundle([_article(2, body)], _synthesis(neutral_headline="Second"))
        checked, results = apply_deterministic([b1, b2])
        assert len(checked) == 2 and len(results) == 2
        assert checked[0].synthesis.unique_facts == [PLAIN_FACT]
        assert checked[1] is b2
        assert b1.synthesis.unique_facts == facts


# --- Conservative removal (stripping a true fact is the worse error) ---------


class TestConservativeRemoval:
    def test_flags_at_forty_percent_of_specifics_withhold_removal(self):
        body = _body("Exports rose 12.5% to $8 billion and added 3,400 jobs.")
        facts = [
            "Exports rose 12.5%.",
            "Exports hit $8 billion.",
            "It added 3,400 jobs.",
            "It cost $45.1 billion.",
            "It cost $67.3 billion.",
        ]
        new_bundle, result = check_bundle(
            _bundle([_article(1, body)], _synthesis(unique_facts=facts))
        )
        assert len(result.flags) == 2  # 2 of 5 checkable specifics
        assert result.removal_withheld is True
        assert result.removed_facts == ()
        assert new_bundle.synthesis.unique_facts == facts

    def test_flags_in_prose_signal_wrong_evidence_and_withhold_removal(self):
        body = _body("Exports rose 12.5% to $8 billion.")
        facts = ["Exports rose 12.5%.", "Exports hit $8 billion."] * 3 + ["It cost $45.1 billion."]
        syn = _synthesis(what_happened="Exports rose 99.9% and then 77.7%.", unique_facts=facts)
        new_bundle, result = check_bundle(_bundle([_article(1, body)], syn))
        assert len(result.flags) == 3  # 3 of 9 specifics: under the ratio
        assert result.removal_withheld is True
        assert "prose" in result.withheld_reason
        assert new_bundle.synthesis.unique_facts == facts

    def test_sole_fact_is_kept_without_a_second_signal(self):
        body = _body("Plain text.")
        syn = _synthesis(unique_facts=["It cost $45.1 billion."])
        new_bundle, result = check_bundle(_bundle([_article(1, body)], syn))
        assert len(result.flags) == 1
        assert result.removed_facts == ()
        assert result.pending_facts == (0,)
        assert new_bundle.synthesis.unique_facts == ["It cost $45.1 billion."]
        report = FidelityReport(clusters=(result,))
        assert "awaiting a second signal" in report.summary_line()

    async def test_sole_fact_is_removed_when_the_spot_check_agrees(self, app_settings):
        body = _body("Plain text.")
        bundle = _bundle([_article(1, body)], _synthesis(unique_facts=["It cost $45.1 billion."]))
        agree = {"records_checked": [{"record_id": "F1", "unsupported_unique_fact_numbers": [1]}]}
        with session_scope() as session:
            checked, report = await run_fidelity([bundle], SpotProvider(agree), session)
        assert checked[0].synthesis.unique_facts == []
        assert report.removed_count == 1
        assert report.clusters[0].pending_facts == ()

    async def test_sole_fact_is_kept_when_the_spot_check_disagrees(self, app_settings):
        body = _body("Plain text.")
        bundle = _bundle([_article(1, body)], _synthesis(unique_facts=["It cost $45.1 billion."]))
        clean = {"records_checked": [{"record_id": "F1"}]}
        with session_scope() as session:
            checked, report = await run_fidelity([bundle], SpotProvider(clean), session)
        assert checked[0].synthesis.unique_facts == ["It cost $45.1 billion."]
        assert report.removed_count == 0

    def test_body_unrelated_to_its_headline_is_not_full_evidence(self):
        # A body about something else (wrong article fetched) never licenses
        # a removal: evidence falls back to the summaries for that article.
        unrelated = "Cricket scores were posted league-wide on Saturday afternoon. " * 30
        art = _article(1, unrelated)
        syn = _synthesis(unique_facts=["It cost $45.1 billion.", PLAIN_FACT])
        new_bundle, result = check_bundle(_bundle([art], syn))
        assert result.evidence == "summaries"
        assert result.removed_facts == ()
        assert new_bundle.synthesis.unique_facts == syn.unique_facts

    def test_body_about_the_cluster_headline_counts_as_full_text(self):
        lead = _article(1, _body("Plain text."))
        other = _article(
            2,
            _body("More plain text."),
            source="ft",
            headline="Markets digest the latest news across trading desks worldwide",
        )
        _, result = check_bundle(_bundle([lead, other], _synthesis()))
        assert result.evidence == "full_text"


# --- Number forms (M5) -------------------------------------------------------


class TestNumberForms:
    @pytest.mark.parametrize(
        ("body_sentence", "synthesis_text"),
        [
            ("Rates rose by a quarter-point on Wednesday.", "Rates rose 25 basis points."),
            ("Rates rose a quarter of a percentage point.", "Rates rose 0.25%."),
            ("Rates rose half a percentage point.", "Rates rose 0.5%."),
            ("Inflation fell half a percent.", "Inflation fell 0.5%."),
            ("Half of the plants closed.", "50% of the plants closed."),
            ("A third of voters agreed.", "33% of voters agreed."),
            ("Two-thirds of voters agreed.", "67% of voters agreed."),
            ("Three quarters of firms hired.", "75% of firms hired."),
            ("The bonus was $50,000.", "The bonus was $50k."),
            ("The bonus was $50k.", "The bonus was $50,000."),
            ("Some 12 thousand people marched.", "Police said 12,000 people marched."),
        ],
    )
    def test_word_and_scale_forms_never_flag(self, body_sentence: str, synthesis_text: str):
        syn = _synthesis(unique_facts=[synthesis_text, PLAIN_FACT])
        new_bundle, result = check_bundle(_bundle([_article(1, _body(body_sentence))], syn))
        assert result.flags == ()
        assert new_bundle.synthesis.unique_facts == [synthesis_text, PLAIN_FACT]

    @pytest.mark.parametrize(
        "derived_fact",
        [
            "Revenue rose $2.2 billion.",  # difference
            "Combined revenue was $12.6 billion.",  # total
            "Revenue rose 42%.",  # percent change
        ],
    )
    def test_derived_figures_are_flagged_not_removed(self, derived_fact: str):
        body = _body("Revenue was $5.2 billion last year and $7.4 billion this year.")
        facts = [derived_fact, "Revenue was $7.4 billion.", PLAIN_FACT]
        new_bundle, result = check_bundle(
            _bundle([_article(1, body)], _synthesis(unique_facts=facts))
        )
        assert [f.derived for f in result.flags] == [True]
        assert result.removed_facts == ()
        assert new_bundle.synthesis.unique_facts == facts
        line = FidelityReport(clusters=(result,)).render_section()
        assert any("derived" in x for x in line)

    def test_invented_figure_is_still_removed(self):
        body = _body("Revenue was $5.2 billion last year and $7.4 billion this year.")
        facts = ["Revenue reached $93.8 billion.", "Revenue was $7.4 billion.", PLAIN_FACT]
        new_bundle, result = check_bundle(
            _bundle([_article(1, body)], _synthesis(unique_facts=facts))
        )
        assert result.removed_facts == ("Revenue reached $93.8 billion.",)
        assert new_bundle.synthesis.unique_facts == facts[1:]

    def test_unrelated_source_figures_do_not_make_an_invented_one_derived(self):
        body = _body(
            "Revenue was $1.2 billion in 2024 and $3.4 billion in 2025; 15 stores "
            "opened, 4 closed, and margins hit 12.5% against 9.75% a year earlier."
        )
        facts = ["Revenue reached $7 billion.", "Revenue was $3.4 billion.", PLAIN_FACT]
        new_bundle, result = check_bundle(
            _bundle([_article(1, body)], _synthesis(unique_facts=facts))
        )
        assert [f.derived for f in result.flags] == [False]
        assert result.removed_facts == ("Revenue reached $7 billion.",)
        assert new_bundle.synthesis.unique_facts == facts[1:]

    @pytest.mark.parametrize(
        ("body_sentence", "invented"),
        [
            ("Second-quarter profit rose sharply.", "Profit rose 25%."),
            ("The second quarter was strong.", "Profit rose 25%."),
            ("A third-party audit was ordered.", "Profit rose 33%."),
            ("Sales fell for a third straight month.", "Sales fell 33%."),
            ("Results in the first half were mixed.", "Results fell 50%."),
            ("It was a half-hearted effort.", "Support fell 50%."),
        ],
    )
    def test_ordinal_and_idiom_fraction_words_are_not_figures(
        self, body_sentence: str, invented: str
    ):
        syn = _synthesis(unique_facts=[invented, PLAIN_FACT])
        _, result = check_bundle(_bundle([_article(1, _body(body_sentence))], syn))
        assert [f.field for f in result.flags] == ["unique_facts[0]"]


# --- Persisted removals (a purged body must not resurrect a fact) -------------


def _purged(bundle: ClusterBundle) -> ClusterBundle:
    """The same cluster after the temporary article text was purged."""
    articles = [a.model_copy(update={"body_text": ""}) for a in bundle.cluster.articles]
    cluster = ClusterDraft(articles=articles, similarities=dict(bundle.cluster.similarities))
    return dataclasses.replace(bundle, cluster=cluster)


class TestPersistedRemovals:
    INVENTED = "Exports reached $45.1 billion."

    def _bundle(self, headline: str = "Synthetic event") -> ClusterBundle:
        art = _article(1, _body("Exports rose 12.5% to $8 billion."))
        summaries = {art.url: _summary("Exports rose 12.5% to $8 billion.")}
        syn = _synthesis(
            neutral_headline=headline, unique_facts=["Exports rose 12.5%.", self.INVENTED]
        )
        return _bundle([art], syn, summaries)

    async def test_removal_is_reapplied_after_the_text_is_purged(self, app_settings):
        clean = {"records_checked": [{"record_id": "F1"}]}
        first = SpotProvider(clean)
        with session_scope() as session:
            checked, _ = await run_fidelity([self._bundle()], first, session)
        assert checked[0].synthesis.unique_facts == ["Exports rose 12.5%."]
        assert first.tracker.calls == 1

        purged = _purged(self._bundle())
        # Without the stored list, summaries-only evidence removes nothing.
        no_store, _ = check_bundle(purged)
        assert no_store.synthesis.unique_facts == ["Exports rose 12.5%.", self.INVENTED]

        second = SpotProvider(clean)
        with session_scope() as session:
            checked, report = await run_fidelity([purged], second, session)
        assert checked[0].synthesis.unique_facts == ["Exports rose 12.5%."]
        assert second.tracker.calls == 0  # identical spot-check prompt: cached
        assert report.clusters[0].evidence == "summaries"
        assert report.removed_count == 1
        assert "re-applied" in report.summary_line()

    async def test_a_different_synthesis_is_not_affected(self, app_settings):
        with session_scope() as session:
            await run_fidelity([self._bundle()], None, session)
        other = _purged(self._bundle(headline="Another synthetic event"))
        with session_scope() as session:
            checked, report = await run_fidelity([other], None, session)
        assert checked[0].synthesis.unique_facts == ["Exports rose 12.5%.", self.INVENTED]
        assert report.removed_count == 0

    def test_last_fact_after_stored_removals_needs_a_second_signal(self):
        # 3 facts, 2 removed on an earlier run: the third is now the
        # cluster's only fact and is kept without corroboration.
        art = _article(1, _body("Exports rose 12.5% to $8 billion."))
        facts = ["It cost $45.1 billion.", "It cost $67.3 billion.", "It cost $98.2 billion."]
        bundle = _bundle([art], _synthesis(unique_facts=facts))
        new_bundle, result = check_bundle(bundle, prior_removals=facts[:2])
        assert result.removed_facts == tuple(facts[:2])
        assert result.pending_facts == (2,)
        assert new_bundle.synthesis.unique_facts == [facts[2]]

    async def test_corroborated_removal_is_persisted(self, app_settings):
        body = _body("Plain text.")
        bundle = _bundle([_article(1, body)], _synthesis(unique_facts=["It cost $45.1 billion."]))
        agree = {"records_checked": [{"record_id": "F1", "unsupported_unique_fact_numbers": [1]}]}
        with session_scope() as session:
            await run_fidelity([bundle], SpotProvider(agree), session)
        with session_scope() as session:
            checked, report = await run_fidelity([_purged(bundle)], None, session)
        assert checked[0].synthesis.unique_facts == []
        assert report.clusters[0].reapplied == 1

    async def test_a_storage_failure_never_undoes_the_removals(self, app_settings, monkeypatch):
        import app.quality.fidelity as fidelity

        def broken(*_args, **_kwargs):
            raise RuntimeError("database is locked")

        monkeypatch.setattr(fidelity, "cache_put", broken)
        with session_scope() as session:
            checked, report = await run_fidelity([self._bundle()], None, session)
        assert checked[0].synthesis.unique_facts == ["Exports rose 12.5%."]
        assert report.error == ""

    async def test_an_unreadable_store_is_not_overwritten(self, app_settings, monkeypatch):
        import app.quality.fidelity as fidelity

        with session_scope() as session:
            await run_fidelity([self._bundle()], None, session)
        saved: list[object] = []

        def unreadable(*_args, **_kwargs):
            raise RuntimeError("bad row")

        monkeypatch.setattr(fidelity, "cache_get", unreadable)
        monkeypatch.setattr(fidelity, "cache_put", lambda *a, **k: saved.append(a))
        with session_scope() as session:
            await run_fidelity([self._bundle()], None, session)
        assert saved == []


# --- Sampled LLM spot-check ----------------------------------------------------


class SpotProvider(LLMProvider):
    """Answers the fidelity schema only; scripted per call."""

    name = "scripted"
    model = "scripted-model"

    def __init__(self, payload=None, fail: bool = False):
        super().__init__(max_concurrency=2, timeout_seconds=5.0)
        self._payload = payload
        self._fail = fail
        self.prompts: list[str] = []

    async def _complete_text(
        self, system, prompt, max_tokens, schema_json=None, model=None
    ) -> tuple[str, TokenUsage]:
        assert schema_json and "records_checked" in schema_json
        self.prompts.append(prompt)
        if self._fail:
            raise RuntimeError("provider down")
        payload = self._payload(prompt) if callable(self._payload) else self._payload
        return json.dumps(payload), TokenUsage(1, 1)


def _spot_bundles() -> list[ClusterBundle]:
    a1 = _article(1, _body("BODY-ONLY sentence that is never sent to the checker."))
    a2 = _article(2, _body("Second story text."), source="ft")
    s1 = {a1.url: _summary("The tariff took effect Monday.", sentence="Tariff summary.")}
    s2 = {a2.url: _summary("The strike ended.", sentence="Strike summary.")}
    b1 = _bundle(
        [a1],
        _synthesis(
            neutral_headline="Tariff story",
            unique_facts=["The tariff took effect Monday.", "The tariff doubles next year."],
        ),
        s1,
    )
    b2 = _bundle([a2], _synthesis(neutral_headline="Strike story"), s2)
    return [b1, b2]


VERDICT = {
    "records_checked": [
        {
            "record_id": "F1",
            "unsupported_unique_fact_numbers": [2, 9],
            "unsupported_statements": ["It matters."],
        }
    ]
}


class TestSpotCheck:
    async def test_one_call_top_ranked_first_summaries_only(self, app_settings):
        provider = SpotProvider(VERDICT)
        with session_scope() as session:
            result = await spot_check(_spot_bundles(), provider, session, k=1)
        assert provider.tracker.calls == 1
        prompt = provider.prompts[0]
        assert "Tariff story" in prompt and "Strike story" not in prompt
        assert "The tariff took effect Monday." in prompt  # key facts sent
        assert "BODY-ONLY" not in prompt  # article bodies are not sent
        assert result.sampled == ("Synthetic headline number 1 about the event",)
        flags = result.flags[0]
        assert [(f.field, f.kind) for f in flags] == [
            ("unique_facts[1]", "llm"),
            ("synthesis", "llm"),
        ]
        assert result.unconfirmed == ()

    async def test_missing_records_are_unconfirmed(self, app_settings):
        provider = SpotProvider({"records_checked": []})
        with session_scope() as session:
            result = await spot_check(_spot_bundles(), provider, session, k=3)
        assert provider.tracker.calls == 1
        assert len(result.unconfirmed) == 2

    async def test_unchanged_rerun_is_cached(self, app_settings):
        first = SpotProvider(VERDICT)
        with session_scope() as session:
            await spot_check(_spot_bundles(), first, session, k=2)
        second = SpotProvider(VERDICT)
        with session_scope() as session:
            result = await spot_check(_spot_bundles(), second, session, k=2)
        assert second.tracker.calls == 0
        assert second.tracker.cache_hits == 1
        assert result.from_cache is True
        assert result.flags[0]

    async def test_provider_failure_is_recorded_not_raised(self, app_settings):
        failing = SpotProvider(fail=True)
        with session_scope() as session:
            result = await spot_check(_spot_bundles(), failing, session, k=2)
        assert result.error
        assert result.flags == {}
        # Nothing was cached: a healthy provider is asked next time.
        healthy = SpotProvider(VERDICT)
        with session_scope() as session:
            await spot_check(_spot_bundles(), healthy, session, k=2)
        assert healthy.tracker.calls == 1

    async def test_zero_sample_makes_no_call(self, app_settings):
        provider = SpotProvider(VERDICT)
        with session_scope() as session:
            result = await spot_check(_spot_bundles(), provider, session, k=0)
        assert provider.tracker.calls == 0
        assert result.sampled == ()


# --- Orchestration ---------------------------------------------------------------


class TestRunFidelity:
    async def test_llm_flags_are_recorded_not_stripped_by_default(self, app_settings):
        provider = SpotProvider(VERDICT)
        with session_scope() as session:
            checked, report = await run_fidelity(_spot_bundles(), provider, session)
        assert checked[0].synthesis.unique_facts == [
            "The tariff took effect Monday.",
            "The tariff doubles next year.",
        ]
        assert any(f.kind == "llm" for _, f in report.flags)

    async def test_llm_flags_may_strip_when_enabled(self, app_settings):
        provider = SpotProvider(VERDICT)
        with session_scope() as session:
            checked, report = await run_fidelity(
                _spot_bundles(), provider, session, strip_llm_flagged=True
            )
        assert checked[0].synthesis.unique_facts == ["The tariff took effect Monday."]
        assert report.removed_count == 1

    async def test_report_events_summary_and_section(self, app_settings):
        body = _body("Plain text.")
        facts = ["It cost $45.1 billion.", PLAIN_FACT]
        bundles = [_bundle([_article(1, body)], _synthesis(unique_facts=facts))]
        with session_scope() as session:
            checked, report = await run_fidelity(
                bundles, SpotProvider(VERDICT), session, llm_sample=0
            )
        events = report.events()
        assert events and all(sev in ("info", "warning") for sev, _ in events)
        assert any("$45.1 billion" in msg and "removed" in msg for _, msg in events)
        assert all(len(msg) <= 490 for _, msg in events)
        assert "1 unsupported" in report.summary_line()
        section = report.render_section()
        assert section[0] == "## Synthesis fidelity"
        assert checked[0].synthesis.unique_facts == [PLAIN_FACT]

    async def test_internal_failure_never_raises(self, app_settings, monkeypatch):
        import app.quality.fidelity as fidelity

        def boom(_bundles, **_kwargs):
            raise ValueError("bad bundle")

        monkeypatch.setattr(fidelity, "apply_deterministic", boom)
        bundles = _spot_bundles()
        with session_scope() as session:
            checked, report = await run_fidelity(bundles, SpotProvider(VERDICT), session)
        assert checked == bundles
        assert report.error
        assert isinstance(report, FidelityReport)

    async def test_spot_check_failure_keeps_deterministic_results(self, app_settings):
        body = _body("Plain text.")
        facts = ["It cost $45.1 billion.", PLAIN_FACT]
        bundles = [_bundle([_article(1, body)], _synthesis(unique_facts=facts))]
        with session_scope() as session:
            checked, report = await run_fidelity(bundles, SpotProvider(fail=True), session)
        assert checked[0].synthesis.unique_facts == [PLAIN_FACT]
        assert report.spot_check is not None and report.spot_check.error
        assert any("spot-check" in msg for _, msg in report.events())


@pytest.mark.parametrize(
    ("body_sentence", "synthesis_text"),
    [
        ("Inflation was 3.4 percent.", "Inflation was 3.4%."),
        ("Oil hit $81.20 a barrel.", "Oil hit $81.2."),
        ("The index fell 1.3 per cent.", "The index fell 1.3%."),
        ("It raised £2.1bn.", "It raised £2.1 billion."),
    ],
)
def test_format_variants_never_flag(body_sentence: str, synthesis_text: str):
    syn = _synthesis(unique_facts=[synthesis_text])
    new_bundle, result = check_bundle(_bundle([_article(1, _body(body_sentence))], syn))
    assert result.flags == ()
    assert new_bundle.synthesis.unique_facts == [synthesis_text]
