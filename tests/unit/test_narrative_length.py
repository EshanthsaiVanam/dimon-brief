"""Length control for the narrative brief (2026-10-01: 4,327 words published
against a 3,200-3,800 target).

The body target must come from the real frame, and an over-long draft gets
one bounded, citation-preserving retry — never a truncation.
"""

from __future__ import annotations

import pytest

from app.briefing.composer import SourceHealth
from app.briefing.narrative import (
    WordBand,
    _url_sources,
    assemble_narrative,
    body_target,
    build_narrative_prompt,
    cited_counts,
    compose_narrative_brief,
    expected_total_words,
    frame_words,
    length_band,
)
from app.config import get_settings
from app.database.engine import session_scope
from app.domain.enums import AuthStatus, ErrorCategory
from app.domain.models import NarrativeBriefModel
from app.llm.base import LLMProvider, TokenUsage
from tests.unit.test_brief_quality import make_bundle, make_context

QUALITY_MIN, QUALITY_MAX = 3200, 3800
_ROUNDUP_RESERVE = 130


@pytest.fixture(autouse=True)
def _quality_band(monkeypatch: pytest.MonkeyPatch):
    """Pin the scorecard band: a developer .env must not move these targets."""
    monkeypatch.setenv("QUALITY_MIN_WORDS", str(QUALITY_MIN))
    monkeypatch.setenv("QUALITY_MAX_WORDS", str(QUALITY_MAX))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


_FILLER = "Officials described the decision as consistent with recent guidance. "  # 9 words


class SequenceProvider(LLMProvider):
    """Returns the queued pieces in order; an Exception entry is raised."""

    name = "sequence-fake"
    model = "stub"

    def __init__(self, pieces: list[NarrativeBriefModel | Exception]) -> None:
        super().__init__()
        self.pieces = list(pieces)
        self.prompts: list[str] = []

    def model_for(self, task: str) -> str:
        return "opus"

    async def _complete_text(self, system, prompt, max_tokens, schema_json=None, model=None):
        self.prompts.append(prompt)
        item = self.pieces.pop(0)
        if isinstance(item, Exception):
            raise item
        return item.model_dump_json(), TokenUsage(10, 100)


def _cite(bundle) -> str:
    art = bundle.cluster.articles[0]
    return f"([{art.source_name}]({art.canonical_url or art.url}))"


def piece_of(words: int, bundles, cite_all: bool = True) -> NarrativeBriefModel:
    """An article of about ``words`` words citing each bundle's publication."""
    cited = bundles if cite_all else bundles[:1]
    citations = " ".join(_cite(b) for b in cited)
    repeats = max(1, (words - len(citations.split())) // 9)
    return NarrativeBriefModel(
        title="Markets Absorb a Day of Connected Shocks",
        article_markdown=f"Coverage led with the development {citations}. " + _FILLER * repeats,
        takeaways=[
            "Inflation in the euro area's largest economies is rising faster than "
            "policymakers expected, and the central bank is signalling concern."
        ]
        * 5,
    )


def five_paper_bundles():
    sources = ["wsj", "ny_times", "financial_times", "washington_post", "ny_post"]
    return [make_bundle(f"Distinct Story Number {i}", sources=[s]) for i, s in enumerate(sources)]


class TestBodyTarget:
    @pytest.mark.parametrize("target_min", [3000, 3200])
    def test_whole_brief_lands_inside_the_quality_band(self, target_min):
        """Writing anywhere in the given range — or right up to the ceiling —
        must publish inside 3,200-3,800 once the frame is added. The live
        .env still carries the old 3,000 minimum, so both are covered."""
        bundles = five_paper_bundles()
        ctx = make_context(bundles, target_min_words=target_min, target_max_words=3800)
        frame = frame_words(ctx)
        target = body_target(ctx, frame)
        assert frame + target.min_words >= QUALITY_MIN
        assert frame + target.max_words <= QUALITY_MAX
        assert frame + target.ceiling <= QUALITY_MAX
        assert target.min_words < target.max_words <= target.ceiling

    def test_frame_is_measured_not_assumed(self):
        """A longer SOURCE HEALTH footer shrinks the body budget."""
        bundles = five_paper_bundles()
        healthy = make_context(bundles)
        failed = [
            SourceHealth(
                source_name=f"paper_{i}",
                ok=False,
                auth_status=AuthStatus.AUTH_REQUIRED,
                reviewed_count=0,
                error_category=ErrorCategory.AUTH_REQUIRED,
                safe_message="Sign-in required; the source was skipped for this edition.",
            )
            for i in range(4)
        ]
        noisy = make_context(bundles, source_health=healthy.source_health + failed)
        assert frame_words(noisy) > frame_words(healthy)
        assert body_target(noisy, frame_words(noisy)).ceiling < (
            body_target(healthy, frame_words(healthy)).ceiling
        )

    def test_frame_reserves_cover_the_live_overshoot(self):
        """2026-10-01: takeaways 186 + roundup 129 + footer 46 + header 27
        sat outside a body budgeted with a flat 300-word allowance."""
        ctx = make_context(five_paper_bundles())
        assert frame_words(ctx) >= 186 + 129 + 27

    def test_prompt_states_range_and_hard_ceiling(self):
        bundles = five_paper_bundles()
        ctx = make_context(bundles, target_min_words=3200, target_max_words=3800)
        target = body_target(ctx, frame_words(ctx))
        prompt = build_narrative_prompt(ctx, bundles)
        assert f"TARGET LENGTH: {target.min_words}-{target.max_words} words" in prompt
        assert f"HARD CEILING: {target.ceiling} words for the article body" in prompt


class TestLengthBand:
    """L11: the writer aims inside the band the scorecard actually checks."""

    def test_band_is_intersection_of_target_and_quality(self):
        ctx = make_context(five_paper_bundles(), target_min_words=3000, target_max_words=4000)
        assert length_band(ctx, quality_min=3200, quality_max=3800) == WordBand(3200, 3800)

    def test_band_keeps_a_narrower_target(self):
        ctx = make_context(five_paper_bundles(), target_min_words=3300, target_max_words=3600)
        assert length_band(ctx, quality_min=3200, quality_max=3800) == WordBand(3300, 3600)

    def test_band_reads_quality_settings_by_default(self, monkeypatch):
        monkeypatch.setenv("QUALITY_MIN_WORDS", "3300")
        get_settings.cache_clear()
        ctx = make_context(five_paper_bundles(), target_min_words=3000, target_max_words=3800)
        assert length_band(ctx) == WordBand(3300, 3800)

    def test_inverted_configuration_never_inverts_the_band(self):
        ctx = make_context(five_paper_bundles(), target_min_words=3000, target_max_words=3100)
        band = length_band(ctx, quality_min=3200, quality_max=3800)
        assert band.min_words <= band.max_words == 3100

    def test_writer_aims_at_the_middle_of_the_scorecard_band(self):
        """3,000-3,800 target with a 3,200 scorecard floor: aim at 3,500, not
        3,400 — a 3,400 aim with a +/-150 range and no roundup lands below 3,200."""
        ctx = make_context(five_paper_bundles(), target_min_words=3000, target_max_words=3800)
        frame = frame_words(ctx)
        target = body_target(ctx, frame)
        assert (target.min_words + target.max_words) // 2 + frame == 3500
        assert target.ceiling + frame == QUALITY_MAX

    def test_explicit_band_overrides_settings(self):
        ctx = make_context(five_paper_bundles(), target_min_words=3000, target_max_words=3800)
        frame = frame_words(ctx)
        target = body_target(ctx, frame, WordBand(3000, 3600))
        assert (target.min_words + target.max_words) // 2 + frame == 3300
        assert target.ceiling + frame == 3600

    def test_low_edge_clears_the_floor_even_without_a_roundup(self):
        """The roundup reserve is in the frame even on days with no roundup."""
        ctx = make_context(five_paper_bundles(), target_min_words=3000, target_max_words=3800)
        frame = frame_words(ctx)
        target = body_target(ctx, frame)
        assert frame - _ROUNDUP_RESERVE + target.min_words >= QUALITY_MIN


class TestCitationCounts:
    def test_counts_per_publication(self):
        bundles = five_paper_bundles()
        sources = _url_sources(bundles)
        wsj = bundles[0].cluster.articles[0].url
        md = f"a ([wsj]({wsj})) b ([wsj]({wsj})) c ([x](https://unknown.example/a))"
        assert cited_counts(md, sources) == {"wsj": 2}

    def test_url_variants_count_for_their_publication(self):
        """M6b: a trailing slash or www. variant is still the same article."""
        bundles = five_paper_bundles()
        sources = _url_sources(bundles)
        url = bundles[0].cluster.articles[0].url
        variant = url.replace("https://", "https://www.") + "/"
        assert cited_counts(f"([wsj]({variant}))", sources) == {"wsj": 1}

    def test_distinct_factiva_articles_stay_distinct(self):
        """Normalization must not merge two Factiva documents: identity lives
        in the accession-number query parameters."""
        viewer = (
            "https://global-factiva-com.ezproxy.lib.utexas.edu/du/article.aspx"
            "?accessionno={a}&cat=a&drn=drn%3Aarchive.newsarticle.{a}"
        )
        bundles = []
        for source, accession in [
            ("wsj", "WSJO000020261001"),
            ("financial_times", "FTCOM0020261001"),
        ]:
            bundle = make_bundle(f"Factiva {source}", sources=[source])
            art = bundle.cluster.articles[0]
            art.url = art.canonical_url = viewer.format(a=accession)
            bundles.append(bundle)
        sources = _url_sources(bundles)
        assert len(set(sources.values())) == 2
        md = " ".join(f"([x]({b.cluster.articles[0].url}))" for b in bundles)
        assert cited_counts(md, sources) == {"wsj": 1, "financial_times": 1}


def piece_with(bundles, counts: dict[int, int], words: int) -> NarrativeBriefModel:
    """An article citing bundle i's article ``counts.get(i, 1)`` times."""
    links: list[str] = []
    for i, bundle in enumerate(bundles):
        links += [_cite(bundle)] * counts.get(i, 1)
    citations = " ".join(links)
    repeats = max(1, (words - len(citations.split())) // 9)
    return NarrativeBriefModel(
        title="Markets Absorb a Day of Connected Shocks",
        article_markdown=f"Coverage led with the development {citations}. " + _FILLER * repeats,
        takeaways=["Inflation is rising faster than policymakers expected this year."] * 5,
    )


class TestOvershootRetry:
    def setup_method(self):
        self.bundles = five_paper_bundles()
        self.ctx = make_context(self.bundles, target_min_words=3200, target_max_words=3800)

    def _over(self) -> NarrativeBriefModel:
        piece = piece_of(3939, self.bundles)  # the 2026-10-01 body
        assert expected_total_words(assemble_narrative(self.ctx, piece)) > QUALITY_MAX
        return piece

    async def test_within_budget_is_one_call(self):
        provider = SequenceProvider([piece_of(3000, self.bundles)])
        _md, _summary, words, _minutes = await compose_narrative_brief(self.ctx, provider)
        assert len(provider.prompts) == 1
        assert words <= QUALITY_MAX

    async def test_overshoot_gets_one_bounded_retry(self):
        short = piece_of(3000, self.bundles)
        provider = SequenceProvider([self._over(), short])
        markdown, *_ = await compose_narrative_brief(self.ctx, provider)
        assert len(provider.prompts) == 2
        retry = provider.prompts[1]
        assert "LENGTH CORRECTION" in retry
        assert "HARD CEILING" in retry
        assert "DRAFT TO CUT" in retry
        # The writer's story material stays in the prompt it cuts against.
        assert "Distinct Story Number 0" in retry
        assert short.article_markdown.strip()[:60] in markdown
        assert expected_total_words(markdown) <= QUALITY_MAX + 10

    async def test_retry_that_drops_a_publication_is_rejected(self):
        over = self._over()
        lossy = piece_of(3000, self.bundles, cite_all=False)
        provider = SequenceProvider([over, lossy])
        markdown, *_ = await compose_narrative_brief(self.ctx, provider)
        assert len(provider.prompts) == 2  # bounded: no third call
        assert over.article_markdown.strip()[:60] in markdown
        for bundle in self.bundles:
            assert (bundle.cluster.articles[0].canonical_url or "") in markdown

    async def test_retry_that_is_not_shorter_is_rejected(self):
        over = self._over()
        longer = piece_of(4200, self.bundles)
        provider = SequenceProvider([over, longer])
        _md, _s, words, _m = await compose_narrative_brief(self.ctx, provider)
        assert len(provider.prompts) == 2
        assert words < word_total(assemble_narrative(self.ctx, longer))

    async def test_failed_retry_keeps_the_draft(self):
        """A retry failure must never cost the day's narrative brief."""
        over = self._over()
        error = RuntimeError("boom")
        error.retryable = False  # type: ignore[attr-defined]
        provider = SequenceProvider([over, error])
        markdown, *_ = await compose_narrative_brief(self.ctx, provider)
        assert over.article_markdown.strip()[:60] in markdown

    async def test_retry_that_thins_a_paper_below_two_citations_is_rejected(self):
        """M6a: the set of papers survives, but WSJ drops from 3 links to 1."""
        over = piece_with(self.bundles, {0: 3}, 3939)
        thinned = piece_with(self.bundles, {0: 1}, 3000)
        provider = SequenceProvider([over, thinned])
        markdown, *_ = await compose_narrative_brief(self.ctx, provider)
        assert len(provider.prompts) == 2
        assert over.article_markdown.strip()[:300] in markdown

    async def test_retry_keeping_two_citations_per_paper_is_accepted(self):
        over = piece_with(self.bundles, {0: 3}, 3939)
        kept = piece_with(self.bundles, {0: 2}, 3000)
        provider = SequenceProvider([over, kept])
        markdown, *_ = await compose_narrative_brief(self.ctx, provider)
        assert kept.article_markdown.strip()[:300] in markdown

    async def test_retry_prompt_asks_to_keep_two_citations(self):
        provider = SequenceProvider([self._over(), piece_of(3000, self.bundles)])
        await compose_narrative_brief(self.ctx, provider)
        assert "at least two citations" in provider.prompts[1]

    async def test_variant_urls_still_guard_the_draft(self):
        """M6b: a draft citing URL variants must not read as citing nothing —
        which would accept any shorter draft, even one dropping a paper."""
        over = self._over()
        text = over.article_markdown
        for bundle in self.bundles:
            url = bundle.cluster.articles[0].url
            text = text.replace(f"({url})", f"({url}/)")
        over = over.model_copy(update={"article_markdown": text})
        lossy = piece_of(3000, self.bundles, cite_all=False)
        provider = SequenceProvider([over, lossy])
        markdown, *_ = await compose_narrative_brief(self.ctx, provider)
        assert len(provider.prompts) == 2
        assert text.strip()[:300] in markdown

    async def test_retry_is_cached_across_reruns(self, app_settings):
        """M6c: a same-day rerun spends neither the writer nor the retry call."""
        first = SequenceProvider([self._over(), piece_of(3000, self.bundles)])
        with session_scope() as session:
            md1, *_ = await compose_narrative_brief(self.ctx, first, session)
        rerun = SequenceProvider([])
        with session_scope() as session:
            md2, *_ = await compose_narrative_brief(self.ctx, rerun, session)
        assert len(first.prompts) == 2
        assert rerun.prompts == []
        assert md1 == md2

    async def test_failed_retry_is_not_repeated_in_recomposition(self):
        """M6c: the pipeline composes up to twice per run; a length retry that
        failed in the first round is not spent again in the second."""
        error = RuntimeError("usage limit")
        error.retryable = False  # type: ignore[attr-defined]
        revised = self._over().model_copy(update={"title": "A Revised Day of Shocks"})
        provider = SequenceProvider([self._over(), error, revised])
        await compose_narrative_brief(self.ctx, provider)
        markdown, *_ = await compose_narrative_brief(
            self.ctx, provider, revision_notes=["Remove the unsupported figure."]
        )
        assert len(provider.prompts) == 3
        assert "A Revised Day of Shocks" in markdown

    async def test_failed_retry_does_not_block_another_run(self):
        error = RuntimeError("usage limit")
        error.retryable = False  # type: ignore[attr-defined]
        provider = SequenceProvider([self._over(), error])
        await compose_narrative_brief(self.ctx, provider)
        other_run = make_context(self.bundles, target_min_words=3200, target_max_words=3800)
        fresh = SequenceProvider([self._over(), piece_of(3000, self.bundles)])
        await compose_narrative_brief(other_run, fresh)
        assert len(fresh.prompts) == 2

    async def test_retry_never_truncates_text(self):
        """The kept article is the model's own text, whole — no cut sentence."""
        provider = SequenceProvider([self._over(), piece_of(3000, self.bundles)])
        markdown, *_ = await compose_narrative_brief(self.ctx, provider)
        body = markdown.split("## TAKEAWAYS")[0].rstrip()
        assert body.endswith(".")


def word_total(markdown: str) -> int:
    return len(markdown.split())
