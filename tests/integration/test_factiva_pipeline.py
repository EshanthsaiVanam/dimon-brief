"""Factiva ingestion through the existing pipeline (synthetic pages + fake CLI)."""

from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

from app.collectors.factiva import FactivaCollector
from app.database import models as db
from app.database.engine import session_scope
from app.domain.enums import BriefingStatus, PipelineCheckpoint, RunStatus
from app.pipeline import make_collectors, run_daily
from tests.conftest import make_claude_settings
from tests.fixtures import factiva_pages as fx
from tests.integration.test_factiva_collector import SelectAllProvider, build_source

FACTIVA_SOURCES = {"wsj", "ny_times", "washington_post", "financial_times"}


def pipeline_settings(app_settings, **overrides):
    """Real app settings (temp DB/dirs) plus Factiva routing."""
    updates = {
        "collector": "factiva",
        "ingestion_mode": "factiva_primary",
        "enable_factiva": True,
        "enable_direct_nypost": True,
        "factiva_publications": "wsj,nyt,wapo,ft",
        "factiva_sections": "Front Page,Business & Finance",
        "factiva_page_delay_seconds": 0.0,
        # The fake CLI answers batch schemas only; digest keeps these
        # pipeline tests deterministic (narrative is covered elsewhere).
        "brief_style": "digest",
        # Fixture corpora are a few articles per paper by design; the
        # representation gate is exercised by its own unit tests.
        "publish_min_articles_per_source": 0,
        "factiva_use_view_all": False,
        "llm_provider": "mock",
    }
    updates.update(overrides)
    return app_settings.model_copy(update=updates)


class RecordingHttpxFetcher:
    """Stands in for network access so a stray direct request is visible."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    async def fetch(self, url: str):
        from app.collectors.base import FetchResult

        self.urls.append(url)
        return FetchResult(url=url, final_url=url, status_code=200, html="<html></html>")


class TestRouting:
    def test_factiva_primary_builds_four_views_plus_nypost(self, app_settings):
        settings = pipeline_settings(app_settings)
        engine = FactivaCollector(settings, build_source(), provider=None)
        collectors = make_collectors(settings, synthetic=False, factiva_engine=engine)
        by_source = {c.source_name: c for c in collectors}
        assert set(by_source) >= FACTIVA_SOURCES
        assert "ny_post" in by_source
        for name in FACTIVA_SOURCES:
            assert "via Factiva" in by_source[name].display_name
        assert "via Factiva" not in by_source["ny_post"].display_name

    def test_no_direct_adapter_for_factiva_titles(self, app_settings):
        """The direct NYT/WSJ/WaPo/FT adapters must not even be constructed."""
        from app.collectors.factiva import FactivaPublicationCollector

        settings = pipeline_settings(app_settings)
        engine = FactivaCollector(settings, build_source(), provider=None)
        collectors = make_collectors(settings, synthetic=False, factiva_engine=engine)
        for collector in collectors:
            if collector.source_name in FACTIVA_SOURCES:
                assert isinstance(collector, FactivaPublicationCollector)

    async def test_no_direct_nyt_request_in_factiva_mode(self, app_settings, monkeypatch):
        """Hard requirement: nothing may contact NYTimes.com in this mode."""
        fetcher = RecordingHttpxFetcher()
        monkeypatch.setattr(
            "app.collectors.base.HttpxFetcher", lambda *a, **k: fetcher, raising=True
        )
        settings = pipeline_settings(app_settings)
        engine = FactivaCollector(settings, build_source(), provider=SelectAllProvider())
        collectors = make_collectors(settings, synthetic=False, factiva_engine=engine)
        for collector in collectors:
            if collector.source_name in FACTIVA_SOURCES:
                await collector.collect(__import__("datetime").datetime.now(), 30)
        assert not any("nytimes.com" in url.lower() for url in fetcher.urls)
        assert not any("wsj.com" in url.lower() for url in fetcher.urls)
        assert not any("washingtonpost.com" in url.lower() for url in fetcher.urls)
        assert not any("ft.com" in url.lower() for url in fetcher.urls)

    def test_direct_only_mode_restores_legacy_adapters(self, app_settings):
        from app.collectors.ny_times import NYTimesCollector

        settings = pipeline_settings(app_settings, ingestion_mode="direct_only")
        collectors = make_collectors(settings, synthetic=False)
        assert any(isinstance(c, NYTimesCollector) for c in collectors)

    def test_run_source_factiva_selects_only_factiva_views(self, app_settings):
        settings = pipeline_settings(app_settings)
        engine = FactivaCollector(settings, build_source(), provider=None)
        collectors = make_collectors(
            settings, synthetic=False, only_source="factiva", factiva_engine=engine
        )
        assert {c.source_name for c in collectors} == FACTIVA_SOURCES

    def test_disabling_factiva_publication_removes_its_view(self, app_settings):
        settings = pipeline_settings(app_settings, factiva_publications="wsj,nyt")
        engine = FactivaCollector(settings, build_source(), provider=None)
        collectors = make_collectors(settings, synthetic=False, factiva_engine=engine)
        assert {c.source_name for c in collectors if "Factiva" in c.display_name} == {
            "wsj",
            "ny_times",
        }


class TestEndToEnd:
    async def test_full_factiva_briefing(self, app_settings, fake_claude, tmp_path):
        """Factiva listings → selection → extraction → existing pipeline → brief."""
        from app.llm.claude_cli import ClaudeCLIProvider

        # model_copy skips validation, so give Path values directly.
        settings = pipeline_settings(
            app_settings, llm_provider="claude_cli", temp_dir=tmp_path / "rt"
        )
        provider = ClaudeCLIProvider(
            make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        )
        engine = FactivaCollector(settings, build_source(), provider=SelectAllProvider())
        collectors = make_collectors(settings, synthetic=False, factiva_engine=engine)
        # Keep the NY Post adapter offline in this test.
        collectors = [c for c in collectors if c.source_name != "ny_post"]

        outcome = await run_daily(settings=settings, collectors=collectors, provider=provider)

        assert outcome.status in (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_WARNINGS)
        assert outcome.briefing_status in (
            BriefingStatus.PUBLISHED,
            BriefingStatus.PUBLISHED_DEGRADED,
        )
        assert outcome.article_count > 0

        with session_scope() as session:
            sources = {s.name for s in session.scalars(select(db.Source)).all()}
            assert sources >= FACTIVA_SOURCES  # four separate publications
            brief = session.get(db.Briefing, outcome.briefing_id)
            assert brief is not None
            text = Path(brief.markdown_path).read_text(encoding="utf-8")
            assert "DIMON BRIEF" in text
            # Publications remain individually attributed in the brief.
            assert "Wall Street Journal" in text or "New York Times" in text

    async def test_factiva_checkpoints_and_stats_recorded(self, app_settings, tmp_path):
        from app.llm.mock import MockProvider

        settings = pipeline_settings(app_settings)
        engine = FactivaCollector(settings, build_source(), provider=SelectAllProvider())
        collectors = [
            c
            for c in make_collectors(settings, synthetic=False, factiva_engine=engine)
            if c.source_name != "ny_post"
        ]
        outcome = await run_daily(settings=settings, collectors=collectors, provider=MockProvider())
        assert outcome.factiva
        assert outcome.factiva["connected"] is True
        assert len(outcome.factiva["editions"]) == 4

        with session_scope() as session:
            run = session.get(db.CollectionRun, outcome.run_id)
            assert run is not None
            metrics = json.loads(run.llm_metrics_json)
            assert "factiva" in metrics
            assert run.checkpoint == PipelineCheckpoint.PERSISTENCE_COMPLETE.value

    async def test_factiva_failure_still_produces_nypost_only_run(self, app_settings):
        """Factiva auth expiry must not stop New York Post."""
        from app.collectors.synthetic import SyntheticCollector
        from app.llm.mock import MockProvider

        settings = pipeline_settings(app_settings)
        engine = FactivaCollector(
            settings, build_source(start_page=fx.login_page()), provider=SelectAllProvider()
        )
        collectors = [
            c
            for c in make_collectors(settings, synthetic=False, factiva_engine=engine)
            if c.source_name != "ny_post"
        ]
        # Synthetic stand-in for the direct NY Post adapter (no network here).
        collectors.append(SyntheticCollector("ny_post"))

        outcome = await run_daily(settings=settings, collectors=collectors, provider=MockProvider())
        assert outcome.status == RunStatus.COMPLETED_WITH_WARNINGS
        assert set(outcome.failed_sources) >= FACTIVA_SOURCES
        assert "ny_post" not in outcome.failed_sources
        assert outcome.article_count > 0

        with session_scope() as session:
            brief = session.get(db.Briefing, outcome.briefing_id)
            assert brief is not None
            text = Path(brief.markdown_path).read_text(encoding="utf-8")
            # The brief discloses the four missing publications honestly.
            assert "NOT PROCESSED" in text
            for display in ("Wall Street Journal", "New York Times", "Washington Post"):
                assert display in text
            for source in FACTIVA_SOURCES:
                row = session.scalar(select(db.Source).where(db.Source.name == source))
                assert row is not None
                assert row.auth_status == "AUTH_REQUIRED"

    async def test_rerun_reuses_selection_and_summary_caches(self, app_settings, tmp_path):
        from app.llm.mock import MockProvider

        settings = pipeline_settings(app_settings)

        async def one_run(provider):
            engine = FactivaCollector(settings, build_source(), provider=SelectAllProvider())
            collectors = [
                c
                for c in make_collectors(settings, synthetic=False, factiva_engine=engine)
                if c.source_name != "ny_post"
            ]
            return await run_daily(settings=settings, collectors=collectors, provider=provider)

        await one_run(MockProvider())
        second = MockProvider()
        outcome = await one_run(second)
        assert outcome.status in (RunStatus.COMPLETED, RunStatus.COMPLETED_WITH_WARNINGS)
        assert second.tracker.cache_hits > 0
        assert second.tracker.calls == 0  # unchanged data => no model calls

    async def test_selection_cached_across_runs(self, app_settings):
        """Second run must not re-ask Claude to triage the same listings."""
        from app.llm.mock import MockProvider

        settings = pipeline_settings(app_settings)
        first_selector = SelectAllProvider()
        engine = FactivaCollector(settings, build_source(), provider=first_selector)
        engine.session_factory = __import__(
            "app.database.engine", fromlist=["get_session_factory"]
        ).get_session_factory()
        collectors = [
            c
            for c in make_collectors(settings, synthetic=False, factiva_engine=engine)
            if c.source_name != "ny_post"
        ]
        await run_daily(settings=settings, collectors=collectors, provider=MockProvider())
        assert first_selector.batches  # triage happened

        second_selector = SelectAllProvider()
        engine2 = FactivaCollector(settings, build_source(), provider=second_selector)
        engine2.session_factory = engine.session_factory
        collectors2 = [
            c
            for c in make_collectors(settings, synthetic=False, factiva_engine=engine2)
            if c.source_name != "ny_post"
        ]
        await run_daily(settings=settings, collectors=collectors2, provider=MockProvider())
        assert second_selector.batches == []  # fully served from cache


class TestModelRouting:
    def test_task_models_resolve(self, fake_claude, tmp_path):
        from app.llm.claude_cli import ClaudeCLIProvider

        provider = ClaudeCLIProvider(
            make_claude_settings(
                fake_claude,
                temp_dir=str(tmp_path / "rt"),
                claude_selection_model="sonnet",
                claude_article_summary_model="sonnet",
                claude_cluster_synthesis_model="opus",
                claude_brief_composition_model="opus",
                claude_editorial_review_model="sonnet",
            )
        )
        assert provider.model_for("listing_selection") == "sonnet"
        assert provider.model_for("article_summary") == "sonnet"
        assert provider.model_for("cluster_synthesis") == "opus"
        assert provider.model_for("brief_composition") == "opus"
        assert provider.model_for("editorial_review") == "sonnet"
        assert provider.model_for("unknown_task") == provider.model

    async def test_model_flag_passed_to_cli(self, fake_claude, tmp_path, monkeypatch):
        from pydantic import BaseModel

        from app.llm.claude_cli import ClaudeCLIProvider

        class Ping(BaseModel):
            ok: bool = True
            word: str = ""

        args_dump = tmp_path / "args.json"
        monkeypatch.setenv("FAKE_CLAUDE_ARGS_DUMP", str(args_dump))
        provider = ClaudeCLIProvider(
            make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        )
        await provider.complete_structured(Ping, "sys", "ping", model="opus")
        argv = json.loads(args_dump.read_text(encoding="utf-8"))
        assert "--model" in argv and "opus" in argv

    async def test_all_opus_configuration_is_allowed(self, fake_claude, tmp_path):
        from app.llm.claude_cli import ClaudeCLIProvider

        provider = ClaudeCLIProvider(
            make_claude_settings(
                fake_claude,
                temp_dir=str(tmp_path / "rt"),
                claude_selection_model="opus",
                claude_article_summary_model="opus",
                claude_cluster_synthesis_model="opus",
                claude_brief_composition_model="opus",
                claude_editorial_review_model="opus",
            )
        )
        for task in (
            "listing_selection",
            "article_summary",
            "cluster_synthesis",
            "brief_composition",
            "editorial_review",
        ):
            assert provider.model_for(task) == "opus"

    async def test_model_change_invalidates_only_that_stage_cache(self, app_settings):
        """Summary cache keys fold in the per-task model."""
        from app.summarization.batch import summarize_articles_batched
        from tests.unit.test_batching import ScriptedBatchProvider, make_article

        class SonnetProvider(ScriptedBatchProvider):
            def model_for(self, task: str) -> str:
                return "sonnet"

        class OpusProvider(ScriptedBatchProvider):
            def model_for(self, task: str) -> str:
                return "opus"

        settings = make_claude_settings("claude")
        articles = [make_article(i) for i in range(3)]
        with session_scope() as session:
            await summarize_articles_batched(articles, SonnetProvider(), session, settings)
        opus = OpusProvider()
        with session_scope() as session:
            _, outcome = await summarize_articles_batched(articles, opus, session, settings)
        assert outcome.from_cache == 0  # different model => regenerated
        assert opus.call_count == 1
