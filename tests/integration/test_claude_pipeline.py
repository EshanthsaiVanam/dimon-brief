"""Full synthetic pipeline runs through the ClaudeCLIProvider + fake CLI."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import delete, select

from app.database import models as db
from app.database.engine import session_scope
from app.domain.enums import BriefingStatus, PipelineCheckpoint, RunStatus
from app.llm.claude_cli import ClaudeCLIProvider
from app.pipeline import run_daily
from tests.conftest import make_claude_settings


@pytest.fixture
def app_settings(app_settings):
    """The fake CLI answers the batch schemas only; digest keeps these tests'
    call accounting stable (narrative has unit and mock-provider coverage)."""
    return app_settings.model_copy(update={"brief_style": "digest"})


def claude_provider(
    fake_claude: str, tmp_path: Path, app_settings, **overrides
) -> ClaudeCLIProvider:
    overrides.setdefault("temp_dir", str(tmp_path / "claude-temp"))
    settings = make_claude_settings(fake_claude, **overrides)
    return ClaudeCLIProvider(settings)


class TestClaudePipeline:
    async def test_full_synthetic_run_publishes(self, app_settings, fake_claude, tmp_path):
        provider = claude_provider(fake_claude, tmp_path, app_settings)
        outcome = await run_daily(synthetic=True, settings=app_settings, provider=provider)
        assert outcome.status == RunStatus.COMPLETED
        assert outcome.briefing_status == BriefingStatus.PUBLISHED
        assert outcome.checkpoint == PipelineCheckpoint.PERSISTENCE_COMPLETE.value
        assert outcome.usage["billing_type"] == "subscription_cli"
        assert outcome.usage["approx_cost_usd"] == 0.0
        assert not outcome.degraded
        # Batching: 15 articles => 2 summary batches + 1 synthesis batch +
        # 1 editorial review — far fewer calls than 15 per-article requests.
        assert int(str(outcome.usage["llm_calls"])) <= 6

        with session_scope() as session:
            brief = session.get(db.Briefing, outcome.briefing_id)
            assert brief is not None
            text = Path(brief.markdown_path).read_text(encoding="utf-8")
            assert "DIMON BRIEF" in text
            assert "Degraded brief" not in text
            run = session.get(db.CollectionRun, outcome.run_id)
            assert run is not None
            assert run.checkpoint == PipelineCheckpoint.PERSISTENCE_COMPLETE.value
            assert "subscription_cli" in run.llm_metrics_json

    async def test_unchanged_rerun_makes_zero_claude_calls(
        self, app_settings, fake_claude, tmp_path
    ):
        first = claude_provider(fake_claude, tmp_path, app_settings)
        await run_daily(synthetic=True, settings=app_settings, provider=first)
        second = claude_provider(fake_claude, tmp_path, app_settings)
        outcome = await run_daily(synthetic=True, settings=app_settings, provider=second)
        assert outcome.status == RunStatus.COMPLETED
        assert second.tracker.calls == 0
        assert second.tracker.cache_hits > 0

    async def test_usage_limit_during_synthesis_publishes_degraded(
        self, app_settings, fake_claude, tmp_path, monkeypatch
    ):
        # Run 1: summaries cached successfully.
        await run_daily(
            synthetic=True,
            settings=app_settings,
            provider=claude_provider(fake_claude, tmp_path, app_settings),
        )
        # Invalidate synthesis + review caches so those stages must call Claude,
        # then hit the usage limit.
        with session_scope() as session:
            session.execute(
                delete(db.LLMCacheEntry).where(
                    db.LLMCacheEntry.task_type.in_(["cluster_synthesis", "editorial_review"])
                )
            )
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "usage_limit")
        provider = claude_provider(fake_claude, tmp_path, app_settings)
        outcome = await run_daily(synthetic=True, settings=app_settings, provider=provider)

        assert outcome.status == RunStatus.COMPLETED_WITH_WARNINGS
        assert outcome.briefing_status == BriefingStatus.PUBLISHED_DEGRADED
        assert outcome.degraded
        with session_scope() as session:
            brief = session.get(db.Briefing, outcome.briefing_id)
            assert brief is not None
            assert brief.status == "PUBLISHED_DEGRADED"
            text = Path(brief.markdown_path).read_text(encoding="utf-8")
            # Honest disclosure + citations still present and valid.
            assert "Degraded brief" in text
            assert "https://synthetic.example/" in text

    async def test_usage_limit_from_start_fails_run(
        self, app_settings, fake_claude, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "usage_limit")
        provider = claude_provider(fake_claude, tmp_path, app_settings)
        outcome = await run_daily(synthetic=True, settings=app_settings, provider=provider)
        # No validated summaries exist => never publish weak output.
        assert outcome.status == RunStatus.FAILED
        assert outcome.briefing_id is None

    async def test_degraded_disabled_fails_instead(
        self, app_settings, fake_claude, tmp_path, monkeypatch
    ):
        await run_daily(
            synthetic=True,
            settings=app_settings,
            provider=claude_provider(fake_claude, tmp_path, app_settings),
        )
        with session_scope() as session:
            session.execute(
                delete(db.LLMCacheEntry).where(db.LLMCacheEntry.task_type == "cluster_synthesis")
            )
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "usage_limit")
        provider = claude_provider(fake_claude, tmp_path, app_settings, enable_degraded_brief=False)
        outcome = await run_daily(
            synthetic=True,
            settings=provider.settings.model_copy(
                update={
                    "database_url": app_settings.database_url,
                    "output_dir": app_settings.output_dir,
                    "temp_dir": app_settings.temp_dir,
                    "lock_dir": app_settings.lock_dir,
                }
            ),
            provider=provider,
        )
        assert outcome.status == RunStatus.FAILED

    async def test_resume_after_limit_reset(self, app_settings, fake_claude, tmp_path, monkeypatch):
        """Limit hit mid-run; after reset a --resume run completes from cache
        without re-collecting or re-summarizing."""
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "usage_limit")
        first = claude_provider(fake_claude, tmp_path, app_settings)
        failed = await run_daily(synthetic=True, settings=app_settings, provider=first)
        assert failed.status == RunStatus.FAILED  # nothing summarizable yet

        monkeypatch.setenv("FAKE_CLAUDE_MODE", "success")
        second = claude_provider(fake_claude, tmp_path, app_settings)
        outcome = await run_daily(settings=app_settings, provider=second, resume=True)
        assert outcome.resumed  # reused stored articles, no re-collection
        assert outcome.status == RunStatus.COMPLETED
        assert outcome.briefing_status == BriefingStatus.PUBLISHED

    async def test_review_rejection_applies_bounded_correction(
        self, app_settings, fake_claude, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "review_reject")
        counter = tmp_path / "counter"
        monkeypatch.setenv("FAKE_CLAUDE_COUNTER_FILE", str(counter))
        provider = claude_provider(fake_claude, tmp_path, app_settings)
        outcome = await run_daily(synthetic=True, settings=app_settings, provider=provider)
        # Reviewer rejected; a narrow correction ran and validated; the
        # corrected brief was REVIEWED AGAIN and passed => published.
        assert outcome.briefing_status == BriefingStatus.PUBLISHED
        assert int((tmp_path / "counter.reviews").read_text()) >= 2
        with session_scope() as session:
            events = session.scalars(
                select(db.RunEvent).where(db.RunEvent.run_id == outcome.run_id)
            ).all()
            assert any("correction applied" in e.safe_message for e in events)
            assert any(
                "review loop: 1 correction round(s); passed" in e.safe_message for e in events
            )

    async def test_a_reviewer_that_never_passes_leaves_a_draft(
        self, app_settings, fake_claude, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "review_reject_always")
        provider = claude_provider(fake_claude, tmp_path, app_settings)
        outcome = await run_daily(synthetic=True, settings=app_settings, provider=provider)
        assert outcome.briefing_status == BriefingStatus.DRAFT_REVIEW_REQUIRED
        with session_scope() as session:
            events = session.scalars(
                select(db.RunEvent).where(db.RunEvent.run_id == outcome.run_id)
            ).all()
            assert any("still rejected" in e.safe_message for e in events)

    async def test_idempotent_same_day_rerun(self, app_settings, fake_claude, tmp_path):
        from sqlalchemy import func

        await run_daily(
            synthetic=True,
            settings=app_settings,
            provider=claude_provider(fake_claude, tmp_path, app_settings),
        )
        await run_daily(
            synthetic=True,
            settings=app_settings,
            provider=claude_provider(fake_claude, tmp_path, app_settings),
        )
        with session_scope() as session:
            briefs = session.scalar(select(func.count(db.Briefing.id)))
            articles = session.scalar(select(func.count(db.Article.id)))
        assert briefs == 1
        assert articles == 15
