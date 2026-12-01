"""Synthesis fidelity inside a full synthetic run (mock provider, synthetic
fixtures): invented unique facts are stripped before composition, recorded as
run events and in the run report, and the brief still publishes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app.briefing.composer import ClusterBundle
from app.clustering.cluster import ClusterDraft
from app.database import models as db
from app.database.engine import session_scope
from app.domain.enums import BriefingStatus, RunStatus
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    KeyFact,
    RankingSignals,
    RetrievedArticle,
)
from app.llm.mock import MockProvider
from app.pipeline import run_daily

INVENTED = "The merger was valued at $987.6 billion, officials said."
TRUE_FACT = "The coverage drew on the publications' own reporting."


class InventingProvider(MockProvider):
    """A synthesizer that slips one invented figure into every cluster's
    unique facts, next to one that carries no specifics at all."""

    def _value_for(self, key: str, spec: dict[str, Any], *args: Any) -> Any:
        if key == "unique_facts":
            return [TRUE_FACT, INVENTED]
        return super()._value_for(key, spec, *args)


async def test_synthetic_run_strips_invented_fact_records_events_and_publishes(app_settings):
    outcome = await run_daily(synthetic=True, settings=app_settings, provider=InventingProvider())

    assert outcome.status == RunStatus.COMPLETED
    assert outcome.briefing_status == BriefingStatus.PUBLISHED

    with session_scope() as session:
        events = session.scalars(
            select(db.RunEvent).where(
                db.RunEvent.run_id == outcome.run_id, db.RunEvent.component == "fidelity"
            )
        ).all()
        warnings = [e.safe_message for e in events if e.severity == "warning"]
        assert warnings, "each fidelity flag becomes a run event"
        assert all("987.6" in m and "(removed)" in m for m in warnings)
        assert any(e.severity == "info" and "synthesis fidelity" in e.safe_message for e in events)

        clusters = session.scalars(
            select(db.StoryCluster).where(db.StoryCluster.run_id == outcome.run_id)
        ).all()
        assert clusters
        for cluster in clusters:
            facts = json.loads(cluster.synthesis_json)["unique_facts"]
            assert facts == [TRUE_FACT]  # the true fact survives; the cluster too

        brief = session.get(db.Briefing, outcome.briefing_id)
        assert brief is not None
        assert "987.6" not in Path(brief.markdown_path).read_text(encoding="utf-8")

    reports = list(Path(app_settings.resolve(app_settings.reports_dir)).glob("dimon-run-*.md"))
    assert reports
    assert "## Synthesis fidelity" in reports[0].read_text(encoding="utf-8")


def _fidelity_bundles(*, purged: bool) -> list[ClusterBundle]:
    """Synthetic clusters as the pipeline's fidelity step receives them; with
    ``purged`` the temporary article text is gone (a catch-up run)."""
    filler = "Officials said the synthetic merger review would continue for weeks. " * 30
    bundles = []
    for n in range(1, 3):
        article = RetrievedArticle(
            source_name="wsj",
            headline=f"Synthetic merger review number {n} advances",
            url=f"https://synthetic.example/wsj/merger-{n}",
            canonical_url=f"https://synthetic.example/wsj/merger-{n}",
            body_text="" if purged else f"The merger was valued at $9.5 billion. {filler}",
        )
        summary = ArticleSummaryModel(
            one_sentence_summary="A synthetic merger review advanced.",
            key_facts=[KeyFact(fact="The merger was valued at $9.5 billion.")],
        )
        synthesis = ClusterSynthesisModel(
            neutral_headline=f"Synthetic merger review {n}",
            what_happened="The merger review advanced.",
            why_it_matters="It shapes the sector.",
            unique_facts=[TRUE_FACT, INVENTED],
        )
        bundles.append(
            ClusterBundle(
                cluster=ClusterDraft(articles=[article], similarities={article.url: 1.0}),
                synthesis=synthesis,
                signals=RankingSignals(),
                score=1.0,
                summaries={article.url: summary},
            )
        )
    return bundles


async def test_fidelity_step_after_purge_still_strips_and_makes_no_calls(app_settings):
    """A catch-up run after the temporary text was purged has only summaries
    as evidence for the same (cached) syntheses; the stored removal list keeps
    the invented fact out — and the writer's input, hence its cache keys,
    unchanged — without asking Claude anything."""
    from app.pipeline import _synthesis_fidelity

    with session_scope() as session:
        runs = [db.CollectionRun(run_date="2026-10-01", status="running") for _ in range(2)]
        session.add_all(runs)
        session.flush()
        first_id, second_id = runs[0].id, runs[1].id

    first = MockProvider()
    with session_scope() as session:
        bundles, lines = await _synthesis_fidelity(
            session, first_id, _fidelity_bundles(purged=False), first, False
        )
    assert [b.synthesis.unique_facts for b in bundles] == [[TRUE_FACT]] * 2
    assert first.tracker.calls == 1  # the spot-check

    second = MockProvider()
    with session_scope() as session:
        bundles, lines = await _synthesis_fidelity(
            session, second_id, _fidelity_bundles(purged=True), second, False
        )
    assert [b.synthesis.unique_facts for b in bundles] == [[TRUE_FACT]] * 2
    assert second.tracker.calls == 0
    assert any("2 re-applied from an earlier run" in line for line in lines)
    assert any("summaries" in line for line in lines)  # evidence was summaries only
    with session_scope() as session:
        events = session.scalars(
            select(db.RunEvent).where(
                db.RunEvent.run_id == second_id, db.RunEvent.component == "fidelity"
            )
        ).all()
        warnings = [e.safe_message for e in events if e.severity == "warning"]
        assert warnings and all("987.6" in m and "(removed)" in m for m in warnings)


async def test_clean_synthetic_run_records_only_the_summary(app_settings):
    outcome = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
    assert outcome.briefing_status == BriefingStatus.PUBLISHED
    with session_scope() as session:
        events = session.scalars(
            select(db.RunEvent).where(
                db.RunEvent.run_id == outcome.run_id, db.RunEvent.component == "fidelity"
            )
        ).all()
        assert [e.severity for e in events] == ["info"]
        assert "0 unsupported" in events[0].safe_message
