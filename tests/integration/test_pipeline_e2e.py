"""End-to-end pipeline tests using synthetic fixtures + the mock provider."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from sqlalchemy import func, select

from app.collectors.synthetic import SyntheticCollector
from app.database import models as db
from app.database.engine import session_scope
from app.domain.enums import AuthStatus, BriefingStatus, ErrorCategory, RunStatus
from app.domain.models import ArticleCandidate, SourceResult
from app.llm.mock import MockProvider
from app.pipeline import SYNTHETIC_SOURCE_NAMES, run_daily


class BrokenCollector(SyntheticCollector):
    """Simulates an expired session for one source."""

    async def collect(self, date: datetime, limit: int) -> SourceResult:
        return SourceResult(
            source_name=self.source_name,
            auth_status=AuthStatus.AUTH_REQUIRED,
            ok=False,
            error_category=ErrorCategory.AUTH_REQUIRED,
            safe_error_message=f"{self.display_name} requires reauthentication. "
            f"Run: python -m app.cli auth-init --source {self.source_name}",
        )

    async def discover_articles(self, date: datetime, limit: int) -> list[ArticleCandidate]:
        return []


class TestSyntheticEndToEnd:
    async def test_full_run_produces_published_brief(self, app_settings):
        outcome = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
        assert outcome.status == RunStatus.COMPLETED
        assert outcome.briefing_status == BriefingStatus.PUBLISHED
        assert outcome.article_count == 15
        assert 4 <= outcome.cluster_count <= 8

        with session_scope() as session:
            brief = session.get(db.Briefing, outcome.briefing_id)
            assert brief is not None
            md = Path(brief.markdown_path)
            html = Path(brief.html_path)
            assert md.exists() and html.exists()
            text = md.read_text(encoding="utf-8")
            assert "DIMON BRIEF" in text
            # Narrative style: one article plus deterministic frame.
            assert "TAKEAWAYS" in text
            assert "SOURCE HEALTH" in text
            assert "https://synthetic.example/" in text  # working links
            assert "<!DOCTYPE html>" in html.read_text(encoding="utf-8")
            assert brief.word_count > 1000
            assert brief.estimated_read_minutes >= 5

        # The run's paper trail is persisted alongside the brief: ranking,
        # gates, and the full editorial-review findings live here, never in
        # the published markdown (review #5).
        reports = list(app_settings.resolve(app_settings.reports_dir).glob("dimon-run-*.md"))
        assert len(reports) == 1
        report_text = reports[0].read_text(encoding="utf-8")
        assert "## Cluster ranking" in report_text
        assert "## Editorial review" in report_text
        assert "COVERED" in report_text
        assert "- Publishable: True" in report_text
        # Reviewed vs collected are labeled distinctly (review #7's 44-vs-71).
        assert "reviewed (" in report_text and "collected)" in report_text

    async def test_header_count_equals_footer_sum(self, app_settings):
        # Review #7: the header said 44 articles reviewed while the footer's
        # per-source "reviewed" counts summed to 71 — the footer was showing
        # raw collected counts under the same label.
        import re

        outcome = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
        with session_scope() as session:
            brief = session.get(db.Briefing, outcome.briefing_id)
            text = Path(brief.markdown_path).read_text(encoding="utf-8")
        header = int(re.search(r"Articles reviewed: (\d+)", text).group(1))
        footer_counts = [
            int(n)
            for n in re.findall(
                r"(?:OK|processed|DEGRADED \(low volume\)) — (\d+) articles reviewed", text
            )
        ]
        assert footer_counts, "footer must carry per-source reviewed counts"
        assert header == sum(footer_counts)

    async def test_rerun_is_idempotent(self, app_settings):
        first = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
        second = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
        with session_scope() as session:
            article_count = session.scalar(select(func.count(db.Article.id)))
            brief_count = session.scalar(select(func.count(db.Briefing.id)))
        assert article_count == first.article_count  # no duplicates
        assert brief_count == 1  # same-day brief updated, not duplicated
        assert second.status == RunStatus.COMPLETED

    async def test_one_source_failing_continues_and_discloses(self, app_settings):
        collectors = [
            BrokenCollector(name) if name == "wsj" else SyntheticCollector(name)
            for name in SYNTHETIC_SOURCE_NAMES
        ]
        outcome = await run_daily(
            settings=app_settings, collectors=collectors, provider=MockProvider()
        )
        assert outcome.status == RunStatus.COMPLETED_WITH_WARNINGS
        assert "wsj" in outcome.failed_sources
        assert outcome.article_count > 0  # other sources still processed

        with session_scope() as session:
            brief = session.get(db.Briefing, outcome.briefing_id)
            assert brief is not None
            text = Path(brief.markdown_path).read_text(encoding="utf-8")
            assert "Sources successfully processed: 4/5" in text
            assert "**Wall Street Journal**: NOT PROCESSED" in text
            assert "auth-init" in text
            wsj_source = session.scalar(select(db.Source).where(db.Source.name == "wsj"))
            assert wsj_source is not None
            assert wsj_source.auth_status == "AUTH_REQUIRED"

    async def test_all_sources_failing_fails_run(self, app_settings):
        collectors = [BrokenCollector(name) for name in SYNTHETIC_SOURCE_NAMES]
        outcome = await run_daily(
            settings=app_settings, collectors=collectors, provider=MockProvider()
        )
        assert outcome.status == RunStatus.FAILED
        assert outcome.briefing_id is None

    async def test_llm_cache_used_on_rerun(self, app_settings):
        provider1 = MockProvider()
        await run_daily(synthetic=True, settings=app_settings, provider=provider1)
        provider2 = MockProvider()
        await run_daily(synthetic=True, settings=app_settings, provider=provider2)
        assert provider2.tracker.cache_hits > 0
        assert provider2.tracker.calls < provider1.tracker.calls


class TestQualityScorecard:
    async def test_every_run_saves_and_reports_its_scorecard(self, app_settings):
        from app.quality.scorecard import load_history, load_scorecard

        outcome = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
        reports = app_settings.resolve(app_settings.reports_dir)
        with session_scope() as session:
            brief = session.get(db.Briefing, outcome.briefing_id)
            day = brief.briefing_date
        card = load_scorecard(reports, day)
        assert card is not None
        assert card.status == outcome.briefing_status.value
        assert card.words > 0 and card.stories_covered > 0
        assert card.citations_per_source, "the brief's citations are counted per paper"
        assert load_history(reports)[0]["briefing_date"] == day
        report = (reports / f"dimon-run-{day}.md").read_text(encoding="utf-8")
        assert "## Quality scorecard" in report
