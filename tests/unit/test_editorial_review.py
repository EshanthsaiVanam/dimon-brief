"""Regression tests for the editorial-review publication requirement.

Every test here encodes a failure from AI review #5 (2026-07-28): the records
block was silently truncated at a global 20k-char cap, so the reviewer never
received records for six covered clusters; the "review unavailable" path
returned publishable=True; and the correction pass laundered a reviewer
disclaimer ("*Editorial review note: ... could not be verified*") into a
PUBLISHED brief past a two-phrase annotation regex.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

from app.briefing.composer import BriefContext, ClusterBundle, SourceHealth, compose_brief
from app.briefing.review import (
    MAX_RECORDS_BLOCK_CHARS,
    _record_batches,
    run_editorial_review,
)
from app.briefing.validator import validate_brief
from app.clustering.cluster import ClusterDraft
from app.domain.enums import AuthStatus, ExtractionStatus
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    RankingSignals,
    RetrievedArticle,
)
from app.llm.base import LLMProvider, TokenUsage

NOW = datetime(2026, 7, 28, 8, 0, tzinfo=UTC)


def make_bundle(
    headline: str, source: str = "wsj", n_facts: int = 0, n_articles: int = 1
) -> ClusterBundle:
    draft = ClusterDraft()
    slug = headline.lower().replace(" ", "-")[:40]
    for i in range(n_articles):
        url = f"https://{source}.example/{slug}-{i}" if i else f"https://{source}.example/{slug}"
        draft.articles.append(
            RetrievedArticle(
                source_name=source,
                headline=headline,
                url=url,
                canonical_url=url,
                body_text="Body text for the story. " * 30,
                published_at=NOW,
                prominence_score=0.8,
                word_count=180,
                extraction_status=ExtractionStatus.EXTRACTED,
            )
        )
        draft.similarities[url] = 0.9
    url = draft.articles[0].url
    synthesis = ClusterSynthesisModel(
        neutral_headline=headline,
        what_happened="Something significant happened today. " * 20,
        why_it_matters="It has broad market implications.",
        whats_new="A new development emerged in the story. " * 10,
        publications_covering=[source],
        unique_facts=[f"Distinct verified fact number {i}. " * 12 for i in range(n_facts)],
    )
    return ClusterBundle(
        cluster=draft,
        synthesis=synthesis,
        signals=RankingSignals(economic_significance=0.8),
        score=5.0,
        summaries={
            url: ArticleSummaryModel(
                one_sentence_summary="Summary of the story.",
                why_it_matters="It matters for markets.",
            )
        },
    )


def make_context(bundles: list[ClusterBundle]) -> BriefContext:
    health = [
        SourceHealth(source_name=s, ok=True, auth_status=AuthStatus.AUTHENTICATED, reviewed_count=5)
        for s in ["ny_post", "washington_post", "ny_times", "wsj", "financial_times"]
    ]
    return BriefContext(
        briefing_date=NOW, bundles=bundles, source_health=health, articles_reviewed=10
    )


class ScriptedProvider(LLMProvider):
    """Returns canned review/correction payloads; review payloads may be a
    callable receiving the prompt so tests can echo the supplied RECORD_IDs."""

    name = "scripted"
    model = "scripted-model"

    def __init__(self, review=None, correction=None, fail_review=False):
        super().__init__(max_concurrency=2, timeout_seconds=5.0)
        self._review = review
        self._correction = correction
        self._fail_review = fail_review
        self.review_calls = 0
        self.review_prompts: list[str] = []
        self.correction_prompts: list[str] = []
        self.calls: list[str] = []

    async def _complete_text(
        self, system, prompt, max_tokens, schema_json=None, model=None
    ) -> tuple[str, TokenUsage]:
        if schema_json and '"publishable"' in schema_json:
            if self._fail_review:
                raise RuntimeError("provider down")
            self.review_calls += 1
            self.review_prompts.append(prompt)
            self.calls.append("review")
            payload = self._review(prompt) if callable(self._review) else self._review
            return json.dumps(payload), TokenUsage(1, 1)
        if schema_json and "corrected_markdown" in schema_json:
            self.correction_prompts.append(prompt)
            self.calls.append("correct")
            if callable(self._correction):
                corrected = self._correction(prompt)
            elif isinstance(self._correction, list):
                corrected = self._correction.pop(0)
            else:
                corrected = self._correction
            return json.dumps({"corrected_markdown": corrected}), TokenUsage(1, 1)
        raise AssertionError(f"unexpected structured task: {schema_json!r:.120}")


def _ids_in(prompt: str) -> list[str]:
    return re.findall(r'"record_id":\s*"([^"]+)"', prompt)


class TestRecordBatches:
    def test_every_bundle_ships_complete_no_global_truncation(self):
        # Review #5: 13 large records overflowed a global 20k slice and the
        # tail clusters were silently dropped. Now every record must appear,
        # individually budgeted, across as many batches as needed.
        bundles = [
            make_bundle(f"Major Story Number {i}", n_facts=24, n_articles=12) for i in range(30)
        ]
        batches = _record_batches(bundles)

        seen_ids: list[str] = []
        for batch in batches:
            block = json.dumps(
                [{"record_id": rid, "headline": b.synthesis.neutral_headline} for rid, b in batch]
            )
            assert len(block) <= MAX_RECORDS_BLOCK_CHARS
            seen_ids += [rid for rid, _ in batch]
        assert seen_ids == [f"R{i + 1}" for i in range(30)]
        assert len(batches) > 1  # this corpus genuinely overflows one call

    def test_typical_day_fits_one_batch(self):
        # Run 20: 13 records split across two review calls, and each call's
        # reviewer flagged the OTHER call's sourced paragraphs as fabricated
        # (the correction then deleted them). A normal day must fit one call.
        bundles = [make_bundle(f"Story {i}", n_facts=12, n_articles=3) for i in range(14)]
        assert len(_record_batches(bundles)) == 1

    def test_multi_batch_manifest_lists_other_records(self):
        from app.briefing.review import _other_records_manifest

        bundles = [
            make_bundle(f"Major Story Number {i}", n_facts=24, n_articles=12) for i in range(30)
        ]
        batches = _record_batches(bundles)
        assert len(batches) > 1
        manifest = _other_records_manifest(batches, 0)
        for rid, bundle in batches[1]:
            assert f'"{rid}"' in manifest
            assert bundle.synthesis.neutral_headline in manifest
        for rid, _ in batches[0]:
            assert f'"record_id": "{rid}"' not in manifest

    def test_single_batch_manifest_says_none(self):
        from app.briefing.review import _other_records_manifest

        batches = _record_batches([make_bundle("Solo Story")])
        assert "none — you hold every record" in _other_records_manifest(batches, 0)

    def test_batch_blocks_are_valid_json_with_headlines(self):
        from app.briefing.review import _bundle_record

        bundle = make_bundle("A Story With Very Long Facts", n_facts=12)
        record = _bundle_record("R1", bundle)
        parsed = json.loads(json.dumps(record, ensure_ascii=False))
        assert parsed["record_id"] == "R1"
        assert parsed["headline"] == "A Story With Very Long Facts"
        assert parsed["article_urls"]

    def test_large_cluster_record_keeps_more_facts(self):
        # Review #7: the 14-member cluster's record got the same flat budget
        # as a 1-article cluster; its figures were unverifiable and the
        # correction pass stripped them. Budgets now scale with cluster size.
        from app.briefing.review import _bundle_record, _record_budget

        small = _bundle_record("R1", make_bundle("Big Story", n_facts=24, n_articles=1))
        large = _bundle_record("R2", make_bundle("Big Story", n_facts=24, n_articles=12))
        assert len(large["unique_facts"]) > len(small["unique_facts"])
        assert len(json.dumps(large, ensure_ascii=False)) <= _record_budget(12)

    def test_small_cluster_budget_unchanged(self):
        from app.briefing.review import MAX_RECORD_CHARS, _bundle_record

        record = _bundle_record("R1", make_bundle("Small Story", n_facts=24, n_articles=1))
        assert len(json.dumps(record, ensure_ascii=False)) <= MAX_RECORD_CHARS

    def test_record_carries_dated_ground_truth(self):
        # Review #7: the reviewer's session/stale-event checks had no dates
        # to check against — records now carry publication and event dates.
        from app.briefing.review import _bundle_record

        bundle = make_bundle("Verdict Story", source="ny_post")
        art = bundle.cluster.articles[0]
        bundle.summaries[art.url].event_date = "2026-01-12"
        record = _bundle_record("R1", bundle)
        assert record["article_dates"] == ["ny_post (live/web, published 2026-07-28)"]
        assert record["event_dates"] == ["ny_post: 2026-01-12"]

    def test_record_event_dates_empty_when_unstated(self):
        from app.briefing.review import _bundle_record

        record = _bundle_record("R1", make_bundle("Fresh Story"))
        assert record["event_dates"] == []
        assert record["article_dates"]


class TestReviewCompleteness:
    async def test_full_confirmation_publishes(self):
        bundles = [make_bundle(f"Story {i}", n_facts=12) for i in range(16)]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        provider = ScriptedProvider(
            review=lambda p: {"publishable": True, "clusters_checked": _ids_in(p)}
        )
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert outcome.publishable
        assert not outcome.unchecked_clusters
        # One call per batch — the whole corpus was reviewed.
        assert provider.review_calls == len(_record_batches(bundles))

    async def test_unconfirmed_cluster_blocks_publication(self):
        # The reviewer omits one RECORD_ID from clusters_checked: that
        # cluster's fidelity checks never ran, so the brief must not publish.
        bundles = [make_bundle(f"Story {i}") for i in range(4)]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        provider = ScriptedProvider(
            review=lambda p: {"publishable": True, "clusters_checked": _ids_in(p)[:-1]}
        )
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert not outcome.publishable
        assert len(outcome.unchecked_clusters) == 1
        assert outcome.unchecked_clusters[0].startswith("R4:")
        assert not outcome.corrected

    async def test_empty_confirmation_blocks_publication(self):
        bundles = [make_bundle("Solo Story")]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        provider = ScriptedProvider(review={"publishable": True})
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert not outcome.publishable
        assert outcome.unchecked_clusters

    async def test_review_unavailable_is_not_publishable(self):
        # Review #5: this path returned publishable=True. An unreviewed brief
        # is delivered only as DRAFT_REVIEW_REQUIRED.
        bundles = [make_bundle("Solo Story")]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        provider = ScriptedProvider(fail_review=True)
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert not outcome.publishable
        assert "unavailable" in outcome.skipped_reason
        assert outcome.markdown == markdown


class TestCorrectionGuard:
    async def test_correction_may_not_add_reviewer_disclaimers(self):
        # Review #5: the correction pass inserted "*Editorial review note:
        # ... could not be verified*" and the result was published. Any
        # reviewer-voice annotation in corrected output keeps the original
        # markdown and marks the brief unpublishable.
        bundles = [make_bundle(f"Story {i}") for i in range(2)]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        laundered = (
            markdown + "\n\n*Editorial review note: This corrections pass checked two clusters; "
            "the rest had no corresponding records supplied for this review and "
            "could not be verified.*"
        )
        provider = ScriptedProvider(
            review=lambda p: {
                "publishable": False,
                "required_corrections": ["Fix the oil figure attribution."],
                "clusters_checked": _ids_in(p),
            },
            correction=laundered,
        )
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert not outcome.publishable
        assert not outcome.corrected
        assert outcome.markdown == markdown

    async def test_clean_correction_is_applied(self):
        bundles = [make_bundle(f"Story {i}") for i in range(2)]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        corrected = markdown.replace("Something significant", "Something notable")
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, "Something notable" in p),
            correction=corrected,
        )
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert outcome.publishable
        assert outcome.corrected
        assert "Something notable" in outcome.markdown


def _verdict(prompt: str, good: bool, correction: str = "Tone down the claim.") -> dict:
    return {
        "publishable": good,
        "required_corrections": [] if good else [correction],
        "clusters_checked": _ids_in(prompt),
    }


def _brief_part(prompt: str) -> str:
    """The brief under review (the records block precedes it)."""
    return prompt.rsplit("BRIEF", 1)[-1]


class TestReviewLoop:
    """write -> check -> correct -> check again -> publish, or correct again.

    2026-10-01: a corrected brief that passed the deterministic checks was
    published with NO second review, and a correction that failed them ended
    the day in DRAFT with no reason recorded and no second attempt. The loop
    re-reviews every accepted correction, feeds validation failures back into
    the next correction, and stops at a round limit (never unbounded).
    """

    def _setup(self):
        bundles = [make_bundle(f"Story {i}") for i in range(2)]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        return bundles, ctx, markdown

    async def test_a_correction_is_reviewed_again_before_publishing(self):
        bundles, ctx, markdown = self._setup()
        first = markdown.replace("Something significant", "Something notable", 1)
        second = first.replace("Something significant", "Something notable")
        # Round 1's correction fixes one paragraph; the re-review finds the
        # other; round 2 fixes it; the third review passes.
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, "Something significant" not in _brief_part(p)),
            correction=[first, second],
        )
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert outcome.publishable
        assert outcome.corrected
        assert provider.review_calls == 3
        assert len(provider.correction_prompts) == 2
        assert outcome.markdown == second.strip()

    async def test_a_reviewer_that_never_passes_stops_at_the_round_limit(self):
        bundles, ctx, markdown = self._setup()
        corrected = markdown.replace("Something significant", "Something notable")
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, False, "Still not right."),
            correction=lambda _p: corrected,
        )
        outcome = await run_editorial_review(
            markdown,
            bundles,
            provider,
            validator=lambda md: validate_brief(md, ctx),
            max_rounds=3,
        )
        assert not outcome.publishable
        assert len(provider.correction_prompts) == 3
        # Every accepted correction was checked again: 1 + 3 reviews.
        assert provider.review_calls == 4
        # The best validated version is kept for the draft.
        assert "Something notable" in outcome.markdown
        assert outcome.rounds == 3

    async def test_validation_failure_is_fed_back_and_retried(self):
        bundles, ctx, markdown = self._setup()
        invented = markdown + "\n\nSee [this](https://invented.example/not-a-source).\n"
        fixed = markdown.replace("Something significant", "Something notable")
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, "Something notable" in p),
            correction=[invented, fixed],
        )
        outcome = await run_editorial_review(
            markdown, bundles, provider, validator=lambda md: validate_brief(md, ctx)
        )
        assert outcome.publishable
        assert outcome.markdown == fixed.strip()
        # The rejected correction was never reviewed; the retry was told why.
        assert provider.review_calls == 2
        assert "invented.example" in provider.correction_prompts[1]
        assert outcome.validation_failures, "the rejection reason must be recorded"

    async def test_correction_is_given_the_approved_article_links(self):
        bundles, ctx, markdown = self._setup()
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, False, "Point the citation at the other article."),
            correction=lambda _p: markdown,
        )
        await run_editorial_review(
            markdown,
            bundles,
            provider,
            validator=lambda md: validate_brief(md, ctx),
            max_rounds=1,
        )
        prompt = provider.correction_prompts[0]
        for bundle in bundles:
            for article in bundle.cluster.articles:
                assert article.url in prompt


class TestAnnotationGate:
    def _validate(self, extra: str):
        bundles = [make_bundle("Gate Story")]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        return validate_brief(markdown + "\n\n" + extra, ctx)

    def test_review5_disclaimer_phrasing_fails_validation(self):
        report = self._validate(
            "*Editorial review note: This corrections pass checked the CXMT cluster "
            "against the supplied source records. The oil cluster had no "
            "corresponding records supplied for this review and could not be "
            "verified.*"
        )
        assert not report.ok
        assert any("unverified-content" in e for e in report.errors)

    def test_original_bracket_phrasing_still_fails(self):
        report = self._validate("[editorial note: treat as unverified]")
        assert not report.ok

    def test_reporting_on_a_newspaper_editorial_is_publishable(self):
        # 2026-10-01: an accurate sentence about a WSJ editorial ("The
        # editorial notes that French yields rose...") drafted a brief the
        # reviewer had passed, because "editorial note" matched "notes that".
        report = self._validate(
            "The editorial notes that French 10-year yields rose above 4.9% this week. "
            "Editorial notes in the paper's opinion pages argued the same."
        )
        assert report.ok, report.errors

    def test_reviewer_note_forms_still_fail(self):
        for leaked in ("Editorial note: claim unverified.", "*Editorial review note: x*"):
            assert not self._validate(leaked).ok, leaked

    def test_journalistic_hedging_is_publishable(self):
        # Genuine reporting language must not trip the reviewer-voice gate.
        report = self._validate(
            "The militia's claims could not be independently verified, and "
            "officials described the video as unverified. Responsibility for "
            "the attack remains unconfirmed."
        )
        assert report.ok

    def test_degraded_notice_is_not_reviewer_voice(self):
        report = self._validate(
            "> **Degraded brief.** No cross-publication framing comparison or "
            "final editorial review was performed."
        )
        assert report.ok


class TestGroundingInTheLoop:
    """Invented specifics are fixed BEFORE the reviewer reads the brief, a
    correction may not add new ones, and later rounds remove flagged claims
    rather than rewrite them (2026-10-01: each rewrite fixed the flagged
    sentence and introduced a new small error, so the loop never converged).
    """

    def _setup(self):
        bundles = [make_bundle(f"Story {i}") for i in range(2)]
        ctx = make_context(bundles)
        markdown, *_ = compose_brief(ctx)
        return bundles, ctx, markdown

    async def test_ungrounded_specifics_are_fixed_before_the_first_review(self):
        bundles, ctx, markdown = self._setup()
        invented = markdown.replace("Something significant", "Something worth 6.67%", 1)
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, True),
            correction=lambda _p: markdown,
        )
        outcome = await run_editorial_review(
            invented,
            bundles,
            provider,
            validator=lambda md: validate_brief(md, ctx),
            grounding=lambda md: ["Unsupported figure 6.67%"] if "6.67%" in md else [],
        )
        assert provider.calls[:2] == ["correct", "review"]
        assert "Unsupported figure 6.67%" in provider.correction_prompts[0]
        assert outcome.publishable
        assert "6.67%" not in outcome.markdown

    async def test_a_correction_that_adds_an_ungrounded_figure_is_rejected(self):
        bundles, ctx, markdown = self._setup()
        adds_figure = markdown.replace("Something significant", "Something worth 6.67%", 1)
        clean_fix = markdown.replace("Something significant", "Something notable")
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, "Something notable" in _brief_part(p)),
            correction=[adds_figure, clean_fix],
        )
        outcome = await run_editorial_review(
            markdown,
            bundles,
            provider,
            validator=lambda md: validate_brief(md, ctx),
            grounding=lambda md: ["Unsupported figure 6.67%"] if "6.67%" in md else [],
        )
        assert outcome.publishable
        assert outcome.markdown == clean_fix.strip()
        assert "Unsupported figure 6.67%" in provider.correction_prompts[1]
        assert any("6.67%" in reason for reason in outcome.validation_failures)

    async def test_later_rounds_remove_flagged_claims_instead_of_rewriting(self):
        bundles, ctx, markdown = self._setup()
        corrected = markdown.replace("Something significant", "Something notable")
        provider = ScriptedProvider(
            review=lambda p: _verdict(p, False, "Still not right."),
            correction=lambda _p: corrected,
        )
        await run_editorial_review(
            markdown,
            bundles,
            provider,
            validator=lambda md: validate_brief(md, ctx),
            max_rounds=2,
        )
        assert "REMOVE" not in provider.correction_prompts[0]
        assert "REMOVE" in provider.correction_prompts[1]


class TestReviewerWriterParity:
    """2026-10-01: the writer is shown WHY IT MATTERS, FRAMING and UNCERTAIN;
    the reviewer's records carried none of them. Every recurring
    "fabrication" that kept the brief in draft (a 2027 disarmament pledge,
    a dropped Powell inquiry, a WSJ "foiled attack" framing, a lawyer's
    caution) was in exactly those fields -- the reviewer flagged sourced
    facts, and strict corrections deleted real reporting."""

    def _bundle(self, n_facts: int = 0):
        bundle = make_bundle("Parity Story", n_facts=n_facts, n_articles=3)
        bundle.synthesis.why_it_matters = "It undercut an earlier inquiry into Powell."
        bundle.synthesis.emphasis_differences = "The WSJ treats it as a foiled attack."
        bundle.synthesis.framing_differences = "The NYT calls it Iraq seizing its own future."
        bundle.synthesis.uncertainties = "A lawyer said the outcome is hard to predict."
        return bundle

    def test_record_carries_every_field_the_writer_sees(self):
        from app.briefing.review import _bundle_record

        record = json.dumps(_bundle_record("R1", self._bundle()), ensure_ascii=False)
        for text in (
            "undercut an earlier inquiry into Powell",
            "treats it as a foiled attack",
            "Iraq seizing its own future",
            "outcome is hard to predict",
        ):
            assert text in record, text

    def test_budget_trimming_never_drops_below_what_the_writer_saw(self):
        from app.briefing.narrative import _story_block
        from app.briefing.review import _bundle_record

        bundle = self._bundle(n_facts=40)
        record = _bundle_record("R1", bundle)
        block = _story_block(1, bundle)
        # The writer sees the first three unique facts and the full framing.
        for fact in bundle.synthesis.unique_facts[:3]:
            assert fact.strip()[:60] in json.dumps(record, ensure_ascii=False)
        assert "foiled attack" in block and "foiled attack" in json.dumps(record)
