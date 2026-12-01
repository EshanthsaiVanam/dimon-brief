"""Single-article brief composition (narrative mode)."""

from __future__ import annotations

from app.briefing.narrative import (
    assemble_narrative,
    build_narrative_prompt,
    compose_narrative_brief,
)
from app.briefing.validator import validate_brief
from app.domain.models import NarrativeBriefModel
from app.llm.base import LLMProvider, TokenUsage
from tests.unit.test_brief_quality import make_bundle, make_context


class NarrativeProvider(LLMProvider):
    """Returns a fixed article that cites the first allowed link it is given."""

    name = "narrative-fake"
    model = "stub"

    def __init__(self, piece: NarrativeBriefModel) -> None:
        super().__init__()
        self.piece = piece
        self.prompts: list[str] = []
        self.models_used: list[str | None] = []

    def model_for(self, task: str) -> str:
        return {"brief_composition": "opus"}.get(task, self.model)

    async def _complete_text(self, system, prompt, max_tokens, schema_json=None, model=None):
        self.prompts.append(prompt)
        self.models_used.append(model)
        return self.piece.model_dump_json(), TokenUsage(10, 100)


def make_piece(bundles) -> NarrativeBriefModel:
    # A compliant piece cites every covered publication at least once (the
    # v4 coverage-citation rule; the validator enforces it — review #7).
    citations = " ".join(
        f"([{art.source_name}]({art.canonical_url}))"
        for bundle in bundles
        for art in bundle.cluster.articles
    )
    body = (
        "The day's defining story unfolded across markets and capitals. "
        f"Coverage led with the central development {citations}. "
        "Connected stories reinforced the same pressure on policy makers. " * 30
    )
    return NarrativeBriefModel(
        title="Markets Absorb a Day of Connected Shocks",
        article_markdown=body,
        takeaways=[
            "Policy risk is rising.",
            "Markets have not priced the shift.",
            "Watch the next Fed meeting.",
        ],
    )


class TestPrompt:
    def test_prompt_carries_stories_and_allowed_citations(self):
        bundles = [make_bundle(f"Distinct Story Number {i}", sources=["wsj"]) for i in range(3)]
        ctx = make_context(bundles)
        prompt = build_narrative_prompt(ctx, bundles)
        for i in range(3):
            assert f"Distinct Story Number {i}" in prompt
        assert "ALLOWED CITATIONS" in prompt
        assert bundles[0].cluster.articles[0].canonical_url in prompt
        assert "words for the article body" in prompt

    def test_prompt_respects_cluster_budget(self):
        bundles = [make_bundle(f"Distinct Story Number {i}") for i in range(20)]
        ctx = make_context(bundles, max_story_clusters=5)
        prompt = build_narrative_prompt(ctx, ctx.bundles[: ctx.max_story_clusters])
        assert "Distinct Story Number 4" in prompt
        assert "Distinct Story Number 10" not in prompt


class TestAssembly:
    def test_frame_is_deterministic(self):
        bundles = [make_bundle("A Major Development", sources=["wsj", "ny_times"])]
        ctx = make_context(bundles, clusters_identified=40)
        piece = make_piece(bundles)
        markdown = assemble_narrative(ctx, piece)
        assert "# DIMON BRIEF" in markdown
        assert "of 40 identified" in markdown
        assert "## Markets Absorb a Day of Connected Shocks" in markdown
        assert "## TAKEAWAYS" in markdown
        assert "- Policy risk is rising." in markdown
        assert "## SOURCE HEALTH" in markdown

    def test_takeaways_capped_at_five(self):
        bundles = [make_bundle("A Major Development")]
        piece = make_piece(bundles)
        piece.takeaways = [f"Takeaway {i}." for i in range(9)]
        markdown = assemble_narrative(make_context(bundles), piece)
        assert markdown.count("- Takeaway") == 5


class TestComposition:
    async def test_composes_article_with_reading_time_and_exec_summary(self):
        bundles = [make_bundle(f"Distinct Story Number {i}") for i in range(8)]
        ctx = make_context(bundles)
        provider = NarrativeProvider(make_piece(bundles))
        markdown, exec_summary, words, minutes = await compose_narrative_brief(ctx, provider)
        assert "Estimated reading time" in markdown
        assert words > 400
        assert minutes >= 1
        assert exec_summary.count("\n- ") + 1 == 5  # deterministic 60-second view
        assert provider.models_used == ["opus"]

    async def test_narrative_passes_citation_validation(self):
        """Links restricted to bundle articles must satisfy the same gate
        that blocks invented citations."""
        bundles = [make_bundle("A Major Development", sources=["wsj", "ny_times"])]
        ctx = make_context(bundles)
        provider = NarrativeProvider(make_piece(bundles))
        markdown, *_ = await compose_narrative_brief(ctx, provider)
        report = validate_brief(markdown, ctx)
        assert report.ok, report.errors

    async def test_invented_link_still_caught_by_validator(self):
        bundles = [make_bundle("A Major Development")]
        ctx = make_context(bundles)
        piece = make_piece(bundles)
        piece.article_markdown += " An extra claim ([source](https://wsj.example/invented))."
        provider = NarrativeProvider(piece)
        markdown, *_ = await compose_narrative_brief(ctx, provider)
        report = validate_brief(markdown, ctx)
        assert not report.ok


class TestPromptRules:
    """Pin the review-#7 structural rules against accidental deletion in
    later prompt edits."""

    def test_narrative_rules_present(self):
        from app.summarization import prompts

        system = prompts.NARRATIVE_BRIEF_SYSTEM
        assert "cite every publication that appears in any story's COVERED BY" in system
        assert "Never close with a catch-all paragraph" in system
        assert "Joint attribution" in system
        assert "Opinion items get at most two to three sentences" in system
        assert "'Ahead:" in system

    def test_review_checks_catch_all_close(self):
        from app.summarization import prompts

        assert "catch-all is a required correction" in prompts.EDITORIAL_REVIEW_SYSTEM

    def test_ipo_price_roles_pinned_in_all_three_rule_lists(self):
        # Review #7: "opened for trading at an IPO price of 8.66" conflated
        # the offer price with the opening trade.
        from app.summarization import prompts

        marker = "offer price"
        assert marker in prompts.NARRATIVE_BRIEF_SYSTEM
        assert marker in prompts.BATCH_CLUSTER_SYNTHESIS_SYSTEM
        assert marker in prompts.EDITORIAL_REVIEW_SYSTEM

    def test_stale_event_rules_pinned(self):
        from app.summarization import prompts

        assert "newest development" in prompts.NARRATIVE_BRIEF_SYSTEM.lower()
        assert "Stale-event framing" in prompts.EDITORIAL_REVIEW_SYSTEM
        assert "event_date" in prompts.BATCH_ARTICLE_SUMMARY_SYSTEM

    def test_time_fidelity_rules_pinned(self):
        # Reviewer round 8: 72% Fed-hike odds presented as final when the
        # record showed them falling to 53.3% by 3:45 p.m. — superseded
        # intraday figures, missing as-of times, and sharpened vague dates
        # are one error class across all three prompt layers.
        from app.summarization import prompts

        assert "MOVING over time" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "as-of time" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "'last week' must not become" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "moving over time" in prompts.BATCH_CLUSTER_SYNTHESIS_SYSTEM
        assert "Superseded figures" in prompts.EDITORIAL_REVIEW_SYSTEM
        # The summary layer is where run 19's 53.3% fall was flattened away
        # before any downstream rule could preserve it.
        assert "Figure trajectories" in prompts.BATCH_ARTICLE_SUMMARY_SYSTEM
        assert "never write process" in prompts.BATCH_ARTICLE_SUMMARY_SYSTEM

    def test_intraday_and_emphasis_rules_pinned(self):
        # Round 9: the 72% carried a day-level date but no intraday label,
        # and a historic circuit-breaker Kospi crash sat in a subordinate
        # clause while its cluster ranked #1.
        from app.summarization import prompts

        assert "NO explicit observation time is reported neutrally" in (
            prompts.NARRATIVE_BRIEF_SYSTEM
        )
        assert "Prefer the latest available" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "STORY 1 is the day's top-ranked story" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "circuit breakers" in prompts.NARRATIVE_BRIEF_SYSTEM
        # Same untimed-figure standard as the writer and reviewer: never a
        # close, and no invented "intraday" label (2026-10-01).
        assert "never a close or a" in prompts.BATCH_CLUSTER_SYNTHESIS_SYSTEM
        assert "is intraday" not in prompts.BATCH_CLUSTER_SYNTHESIS_SYSTEM
        assert "R1 is the day's" in prompts.EDITORIAL_REVIEW_SYSTEM
        assert "circuit breaker" in prompts.EDITORIAL_REVIEW_SYSTEM

    def test_untimed_figures_same_standard_for_writer_and_reviewer(self):
        # 2026-10-01: the writer was told to call an untimed figure
        # "intraday"; the reviewer then flagged "in intraday trading" as
        # unsupported because the record never said so. Both now apply one
        # rule: neutral phrasing, no close/final, no invented time qualifier.
        from app.summarization import prompts

        writer = prompts.NARRATIVE_BRIEF_SYSTEM
        reviewer = prompts.EDITORIAL_REVIEW_SYSTEM
        assert "described as intraday" not in writer
        assert "'were trading at'" in writer
        assert "never as a closing, settlement, or final" in writer
        assert "Never add a time qualifier the material does not state" in writer
        assert "'intraday'" in writer
        assert "Untimed market figures (the writer follows the same rule)" in reviewer
        assert "'were trading at'" in reviewer
        assert "never flag it for lacking an observation time" in reviewer
        assert "close, settlement, or final figure is a required correction" in reviewer
        assert "time qualifier the records do not state ('intraday'" in reviewer

    def test_untimed_figure_rule_bumped_prompt_versions(self):
        from app.summarization import prompts

        assert prompts.NARRATIVE_BRIEF_VERSION == "v12"
        assert prompts.EDITORIAL_REVIEW_VERSION == "v12"

    def test_length_rules_pinned(self):
        from app.summarization import prompts

        assert "NEVER past the HARD CEILING" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "HARD CEILING: {ceiling} words" in prompts.NARRATIVE_BRIEF_PROMPT
        retry = " ".join(prompts.NARRATIVE_LENGTH_RETRY.split())
        assert "Add nothing" in retry
        assert "deleting whole sentences" in retry
        assert "at least one citation for every publication" in retry

    def test_causal_hedging_rules_pinned(self):
        # Reviewer round 8: "the energy shock is now driving rate
        # expectations" — causality as established fact. The writer's own
        # analysis may argue causality only when framed, hedged, grounded,
        # and never attributed to a publication.
        from app.summarization import prompts

        assert "Causal claims stated as reported fact" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "never attributed to a publication" in prompts.NARRATIVE_BRIEF_SYSTEM
        assert "Causality:" in prompts.EDITORIAL_REVIEW_SYSTEM


class TestEventDates:
    def test_story_block_emits_event_dates_when_stated(self):
        from app.briefing.narrative import _story_block

        bundle = make_bundle("Verdict Story", sources=["ny_post"])
        art = bundle.cluster.articles[0]
        bundle.summaries[art.url].event_date = "2026-01-12"
        block = _story_block(1, bundle)
        assert "EVENT DATES: New York Post: 2026-01-12" in block

    def test_story_block_omits_event_dates_when_unstated(self):
        from app.briefing.narrative import _story_block

        bundle = make_bundle("Fresh Story", sources=["wsj"])
        block = _story_block(1, bundle)
        assert "EVENT DATES" not in block
        assert "SOURCE DATES: " in block
