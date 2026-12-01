"""Offline extractive provider: schema-valid, extractive, never invents."""

from __future__ import annotations

from app.domain.models import ArticleSummaryModel, ClusterSynthesisModel
from app.llm.offline import OfflineProvider, _terminated, distinct_sentences


def _system_for(_model) -> str:
    # complete_structured appends the model's schema itself.
    return "Return JSON."


class TestHelpers:
    def test_distinct_sentences_drops_repeats(self):
        text = "Rates held. Rates held. Oil rose! Stocks fell."
        assert distinct_sentences(text, 3) == "Rates held. Oil rose! Stocks fell."

    def test_distinct_sentences_limit(self):
        assert distinct_sentences("A one. B two. C three.", 2) == "A one. B two."

    def test_terminated_adds_missing_period(self):
        assert _terminated("Chips demand soars") == "Chips demand soars."
        assert _terminated("Already done.") == "Already done."
        assert _terminated("He said “no”") == "He said “no”"


class TestOfflineProvider:
    async def test_article_summary_is_extractive(self):
        p = OfflineProvider()
        prompt = "HEADLINE: Fed holds\nARTICLE TEXT: The Fed held rates steady. Markets rose"
        out = await p.complete_structured(
            ArticleSummaryModel, _system_for(ArticleSummaryModel), prompt
        )
        assert out.one_sentence_summary == "The Fed held rates steady. Markets rose."
        assert out.why_it_matters == ""
        assert out.key_facts == []
        assert out.market_relevance == 0.0

    async def test_cluster_synthesis_has_no_placeholder_or_opinion(self):
        p = OfflineProvider()
        prompt = (
            "EVENT WORKING TITLE: Fed holds rates\n"
            "Summary: The Fed held rates steady.\n"
            "Summary: The Fed held rates steady.\n"
            "Summary: Powell signaled patience."
        )
        out = await p.complete_structured(
            ClusterSynthesisModel, _system_for(ClusterSynthesisModel), prompt
        )
        assert out.neutral_headline == "Fed holds rates"
        assert out.what_happened == "The Fed held rates steady. Powell signaled patience."
        for field in ("why_it_matters", "whats_new", "framing_differences", "uncertainties"):
            assert getattr(out, field) == ""
        assert "Mock" not in out.model_dump_json()

    async def test_reports_zero_cost(self):
        p = OfflineProvider()
        await p.complete_structured(
            ArticleSummaryModel, _system_for(ArticleSummaryModel), "ARTICLE TEXT: x."
        )
        summary = p.tracker.summary()
        assert summary["billing_type"] == "none"
        assert summary["approx_cost_usd"] == 0.0
