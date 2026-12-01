"""RSS mode degrades gracefully: scaled targets, flagged prompts, disclosure."""

from __future__ import annotations

from datetime import UTC, datetime

from app.briefing.composer import BriefContext, mode_note_lines
from app.briefing.narrative import length_band
from app.collectors.rss import RSS_ABSTRACT_NOTE
from app.config import Settings
from app.domain.models import RetrievedArticle
from app.llm.mock import MockProvider
from app.llm.offline import OfflineProvider
from app.pipeline import _mode_note, abstract_mode_settings
from app.summarization import prompts
from app.summarization.batch import _text_note
from app.summarization.pipeline import _body_with_note


def _art(abstract_only: bool, url: str = "https://example.com/a") -> RetrievedArticle:
    return RetrievedArticle(
        source_name="wsj",
        headline="Fed holds rates",
        url=url,
        body_text="The Fed held rates steady.",
        extraction_notes=RSS_ABSTRACT_NOTE if abstract_only else "",
    )


class TestAbstractModeSettings:
    def test_all_abstract_corpus_gets_rss_targets(self):
        s = Settings(_env_file=None)
        scaled = abstract_mode_settings(s, [_art(True), _art(True, "https://e.com/b")])
        assert scaled.brief_target_min_words == s.rss_brief_target_min_words
        assert scaled.brief_target_max_words == s.rss_brief_target_max_words
        assert scaled.quality_min_words == s.rss_brief_target_min_words
        assert scaled.quality_max_words == s.rss_brief_target_max_words
        # The original settings object is not mutated.
        assert s.brief_target_min_words == 3000

    def test_full_text_or_mixed_corpus_unchanged(self):
        s = Settings(_env_file=None)
        assert abstract_mode_settings(s, [_art(False)]) is s
        assert abstract_mode_settings(s, [_art(True), _art(False, "https://e.com/b")]) is s
        assert abstract_mode_settings(s, []) is s


class TestLengthBand:
    def _ctx(self, low: int, high: int) -> BriefContext:
        return BriefContext(
            briefing_date=datetime.now(UTC),
            bundles=[],
            source_health=[],
            articles_reviewed=0,
            target_min_words=low,
            target_max_words=high,
        )

    def test_quality_floor_above_target_ceiling_is_ignored(self):
        band = length_band(self._ctx(900, 1800), quality_min=3200, quality_max=3800)
        assert (band.min_words, band.max_words) == (900, 1800)

    def test_full_text_band_unchanged(self):
        band = length_band(self._ctx(3000, 3800), quality_min=3200, quality_max=3800)
        assert (band.min_words, band.max_words) == (3200, 3800)


class TestPromptFlags:
    def test_batch_note_flags_abstracts(self):
        assert prompts.ABSTRACT_ONLY_NOTE in _text_note(_art(True), truncated=False)
        assert "TRUNCATED" in _text_note(_art(False), truncated=True)
        assert _text_note(_art(False), truncated=False) == ""

    def test_single_prompt_body_flags_abstracts(self):
        assert _body_with_note(_art(True)).startswith(prompts.ABSTRACT_ONLY_NOTE)
        assert _body_with_note(_art(False)) == "The Fed held rates steady."

    async def test_offline_provider_ignores_the_note(self):
        from app.domain.models import ArticleSummaryModel

        p = OfflineProvider()
        prompt = prompts.ARTICLE_SUMMARY_PROMPT.format(
            publication="wsj",
            headline="Fed holds rates",
            section="markets",
            article_type="reporting",
            published="unknown",
            body=_body_with_note(_art(True)),
        )
        out = await p.complete_structured(ArticleSummaryModel, "Return JSON.", prompt)
        assert out.one_sentence_summary == "The Fed held rates steady."


class TestDisclosure:
    def test_rss_offline_brief_says_what_it_is(self):
        note = _mode_note([_art(True)], OfflineProvider())
        assert "RSS headlines and abstracts" in note
        assert "Offline mode" in note

    def test_full_text_llm_brief_has_no_note(self):
        assert _mode_note([_art(False)], MockProvider()) == ""

    def test_header_lines(self):
        ctx = BriefContext(
            briefing_date=datetime.now(UTC),
            bundles=[],
            source_health=[],
            articles_reviewed=0,
            mode_note="Light brief.",
        )
        assert mode_note_lines(ctx) == ["", "*Light brief.*"]
        ctx.mode_note = ""
        assert mode_note_lines(ctx) == []
