"""Replay harness: re-run writing + review over stored days, read-only.

The DB is seeded by the synthetic pipeline (MockProvider, synthetic.example
URLs only) — no real article text anywhere.
"""

from __future__ import annotations

import argparse
import json
from datetime import date, timedelta
from pathlib import Path

from sqlalchemy import func, select

from app.database import models as db
from app.database.engine import session_scope
from app.llm.mock import MockProvider
from app.pipeline import run_daily
from app.quality.replay import (
    find_replay_runs,
    read_only_session,
    reconstruct_day,
    run_replay,
)
from app.quality.scorecard import HISTORY_FILE


def _counts() -> dict[str, int]:
    tables = (
        db.Briefing,
        db.CollectionRun,
        db.StoryCluster,
        db.ClusterMembership,
        db.Article,
        db.LLMCacheEntry,
        db.RunEvent,
    )
    with session_scope() as session:
        return {
            t.__tablename__: session.scalar(select(func.count()).select_from(t)) for t in tables
        }


def _snapshot(directory: Path) -> dict[str, bytes]:
    if not directory.exists():
        return {}
    return {p.name: p.read_bytes() for p in directory.iterdir() if p.is_file()}


async def _seed(app_settings) -> str:
    outcome = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
    with session_scope() as session:
        run = session.get(db.CollectionRun, outcome.run_id)
        assert run is not None
        return run.run_date


async def _seed_two_days(app_settings) -> tuple[str, str]:
    """Yesterday's run (re-dated) and today's run."""
    first = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
    with session_scope() as session:
        run = session.get(db.CollectionRun, first.run_id)
        assert run is not None
        today = run.run_date
        yesterday = (date.fromisoformat(today) - timedelta(days=1)).isoformat()
        run.run_date = yesterday
    await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
    return yesterday, today


class TestReconstruction:
    async def test_rebuilds_covered_bundles_from_stored_rows(self, app_settings):
        run_date = await _seed(app_settings)
        with read_only_session() as session:
            runs = find_replay_runs(session, days=5)
            assert [d for d, _ in runs] == [run_date]
            day = reconstruct_day(session, runs[0][1], app_settings)
            stored = session.scalars(
                select(db.StoryCluster)
                .where(db.StoryCluster.run_id == runs[0][1])
                .order_by(db.StoryCluster.id)
            ).all()
            run = session.get(db.CollectionRun, runs[0][1])
            assert run is not None

            assert day.briefing_date == run_date
            assert len(day.bundles) == len(stored) > 0
            # Rank order and the stored syntheses / scores survive intact.
            assert [b.synthesis.neutral_headline for b in day.bundles] == [
                db_row_headline(c) for c in stored
            ]
            assert [b.score for b in day.bundles] == [c.importance_score for c in stored]
            for bundle in day.bundles:
                assert bundle.cluster.articles, "every covered cluster has its members"
                for art in bundle.cluster.articles:
                    assert art.source_name and art.headline and art.url
                    assert art.body_text == "", "body text is never needed nor loaded"
            # Summaries come back from the item-level cache where present.
            assert any(b.summaries for b in day.bundles)
            assert day.ctx.articles_reviewed == run.article_count
            assert day.allow_synthetic is True
            assert day.original_markdown and "DIMON BRIEF" in day.original_markdown

    async def test_only_dates_with_clusters_and_newest_first(self, app_settings):
        yesterday, today = await _seed_two_days(app_settings)
        with session_scope() as session:
            # A failed run (no clusters) on a third date is not replayable.
            session.add(db.CollectionRun(run_date="2000-01-01", status="failed"))
        with read_only_session() as session:
            assert [d for d, _ in find_replay_runs(session, days=5)] == [today, yesterday]
            assert [d for d, _ in find_replay_runs(session, days=1)] == [today]


def db_row_headline(row: db.StoryCluster) -> str:
    return json.loads(row.synthesis_json)["neutral_headline"]


class TestReplay:
    async def test_report_compares_before_and_after(self, app_settings, capsys):
        run_date = await _seed(app_settings)
        result = await run_replay(app_settings, MockProvider(), days=5)

        assert result.path.parent == app_settings.resolve(app_settings.reports_dir)
        assert result.path.name.startswith("replay-") and result.path.suffix == ".md"
        text = result.path.read_text(encoding="utf-8")
        assert text == result.text
        assert run_date in text
        for column in ("Words", "Stories", "Citations", "Review rounds", "Ungrounded", "Published"):
            assert column in text
        assert "Summary:" in text
        assert "saved scorecard" in text  # the pipeline saved one for this day

        [comparison] = result.comparisons
        assert comparison.error == ""
        assert comparison.before is not None and comparison.after is not None
        assert comparison.after.published
        assert comparison.after.stories_covered == comparison.before.stories_covered
        assert comparison.after.citations_per_source

    async def test_replay_never_writes_pipeline_state(self, app_settings):
        await _seed(app_settings)
        reports = app_settings.resolve(app_settings.reports_dir)
        briefs = app_settings.resolve(app_settings.output_dir)
        alerts = app_settings.resolve(app_settings.alerts_dir)
        counts_before = _counts()
        reports_before = _snapshot(reports)
        briefs_before = _snapshot(briefs)
        alerts_before = _snapshot(alerts)

        result = await run_replay(app_settings, MockProvider(), days=5)

        assert _counts() == counts_before, "no DB row added, removed or cached"
        assert _snapshot(briefs) == briefs_before, "no brief file written"
        assert _snapshot(alerts) == alerts_before, "nothing alerted or sent"
        reports_after = _snapshot(reports)
        new_files = set(reports_after) - set(reports_before)
        assert new_files == {result.path.name}, "only the replay report is new"
        for name, content in reports_before.items():
            assert reports_after[name] == content, f"{name} was modified"
        assert HISTORY_FILE in reports_before  # and it is byte-identical (above)

    async def test_baseline_recomputed_when_no_saved_scorecard(self, app_settings):
        run_date = await _seed(app_settings)
        reports = app_settings.resolve(app_settings.reports_dir)
        (reports / f"quality-{run_date}.json").unlink()

        result = await run_replay(app_settings, MockProvider(), days=5)

        [comparison] = result.comparisons
        assert comparison.before is not None
        assert comparison.baseline_source == "recomputed from stored brief"
        assert comparison.before.words > 0 and comparison.before.citations_per_source
        assert "recomputed from stored brief" in result.text

    async def test_failed_day_is_reported_and_skipped(self, app_settings):
        yesterday, today = await _seed_two_days(app_settings)
        with session_scope() as session:
            run_ids = session.scalars(
                select(db.CollectionRun.id).where(db.CollectionRun.run_date == yesterday)
            ).all()
            for cluster in session.scalars(
                select(db.StoryCluster).where(db.StoryCluster.run_id.in_(run_ids))
            ):
                cluster.synthesis_json = "{not json"

        result = await run_replay(app_settings, MockProvider(), days=5)

        by_date = {c.briefing_date: c for c in result.comparisons}
        assert set(by_date) == {today, yesterday}
        assert by_date[yesterday].error and by_date[yesterday].after is None
        assert by_date[today].error == "" and by_date[today].after is not None
        assert f"{yesterday}: SKIPPED" in result.text
        assert "1 replayed, 1 skipped" in result.text

    async def test_replay_crash_on_one_day_does_not_abort(self, app_settings, monkeypatch):
        import app.quality.replay as replay_module

        yesterday, today = await _seed_two_days(app_settings)
        real = replay_module.replay_day

        async def crash_today(day, provider, settings):
            if day.briefing_date == today:
                raise RuntimeError("boom")
            return await real(day, provider, settings)

        monkeypatch.setattr(replay_module, "replay_day", crash_today)
        result = await run_replay(app_settings, MockProvider(), days=5)

        by_date = {c.briefing_date: c for c in result.comparisons}
        assert by_date[today].error == "replay failed (RuntimeError)"
        assert by_date[today].before is not None, "the baseline is still reported"
        assert by_date[yesterday].after is not None
        assert f"{today}: SKIPPED — replay failed" in result.text

    async def test_dead_provider_yields_a_draft_not_a_crash(self, app_settings):
        await _seed(app_settings)

        class Down(MockProvider):
            async def _complete_text(
                self, system, prompt, max_tokens, schema_json=None, model=None
            ):
                raise _NotRetryable("provider down")

        result = await run_replay(app_settings, Down(), days=5)

        [comparison] = result.comparisons
        assert comparison.after is not None and not comparison.after.published
        assert any("digest used" in n for n in comparison.notes)
        assert any(n.startswith("review:") for n in comparison.notes)

    async def test_nothing_to_replay_still_reports(self, app_settings):
        result = await run_replay(app_settings, MockProvider(), days=5)
        assert result.comparisons == []
        assert "No stored runs with story clusters" in result.text

    async def test_rejected_draft_is_recomposed_once_like_the_pipeline(self, app_settings):
        await _seed(app_settings)
        settings = app_settings.model_copy(update={"claude_review_max_rounds": 1})
        provider = _RejectFirstReview()

        result = await run_replay(settings, provider, days=5)

        [comparison] = result.comparisons
        assert comparison.after is not None and comparison.after.published
        assert "recomposed under 1 reviewer correction(s)" in comparison.notes
        assert provider.reviews == 2 and provider.compositions == 2

    async def test_review_disabled_skips_the_review(self, app_settings):
        await _seed(app_settings)
        settings = app_settings.model_copy(update={"claude_enable_final_review": False})
        provider = _RejectFirstReview()

        result = await run_replay(settings, provider, days=5)

        [comparison] = result.comparisons
        assert provider.reviews == 0 and provider.compositions == 1
        assert comparison.after is not None and comparison.after.review_rounds == 0

    async def test_degraded_original_replays_as_digest_without_review(self, app_settings):
        run_date = await _seed(app_settings)
        with session_scope() as session:
            run = session.scalars(
                select(db.CollectionRun).where(db.CollectionRun.run_date == run_date)
            ).one()
            run.llm_metrics_json = json.dumps({"degraded": True})
            session.add(
                db.RunEvent(
                    run_id=run.id,
                    severity="warning",
                    component="llm",
                    safe_message="degraded mode: usage limit",
                )
            )

        class NoCalls(MockProvider):
            async def _complete_text(self, *args, **kwargs):
                raise AssertionError("a degraded day makes no LLM call")

        with read_only_session() as session:
            day = reconstruct_day(session, find_replay_runs(session, 1)[0][1], app_settings)
            assert day.ctx.degraded and day.ctx.degraded_reason == "usage limit"
        result = await run_replay(app_settings, NoCalls(), days=5)

        [comparison] = result.comparisons
        assert comparison.after is not None
        assert comparison.after.status == "PUBLISHED_DEGRADED"
        assert comparison.after.review_rounds == 0
        assert any("degraded" in n for n in comparison.notes)

    async def test_baseline_failure_is_noted_not_fatal(self, app_settings, monkeypatch):
        import app.quality.replay as replay_module

        await _seed(app_settings)

        def broken(day, settings):
            raise RuntimeError("bad baseline")

        monkeypatch.setattr(replay_module, "baseline_for", broken)
        result = await run_replay(app_settings, MockProvider(), days=5)

        [comparison] = result.comparisons
        assert comparison.before is None and comparison.after is not None
        assert comparison.baseline_source == "no baseline (failed: RuntimeError)"


class TestSummaryLine:
    @staticmethod
    def _card(day: str, words: int, published: bool = True):
        from app.quality.scorecard import compute_scorecard

        return compute_scorecard(
            briefing_date=day,
            status="PUBLISHED" if published else "DRAFT_REVIEW_REQUIRED",
            markdown="",
            words=words,
            stories_covered=10,
            sources=[],
            url_sources={},
            review_rounds=1,
            grounding_flags=0,
            duration_seconds=None,
        )

    def test_before_and_after_use_the_same_days(self):
        from app.quality.replay import DayComparison, summary_line

        line = summary_line(
            [
                DayComparison(
                    "2026-10-02",
                    2,
                    before=self._card("2026-10-02", 3000, False),
                    after=self._card("2026-10-02", 3400),
                ),
                # No baseline: excluded from both sides of every comparison.
                DayComparison("2026-10-01", 1, after=self._card("2026-10-01", 9000)),
                DayComparison("2026-09-30", 0, error="reconstruction failed (ValueError)"),
            ]
        )
        assert line.startswith("Summary: 2 replayed, 1 skipped")
        assert "published 0/1 → 1/1" in line
        assert "mean words 3,000 → 3,400" in line

    def test_no_baselines_at_all(self):
        from app.quality.replay import DayComparison, summary_line

        line = summary_line([DayComparison("2026-10-01", 1, after=self._card("2026-10-01", 1))])
        assert "no day had a baseline" in line


class _RejectFirstReview(MockProvider):
    """The first editorial review rejects with one correction; everything
    else is the mock. Counts writer and reviewer calls."""

    def __init__(self) -> None:
        super().__init__()
        self.reviews = 0
        self.compositions = 0

    async def _complete_text(self, system, prompt, max_tokens, schema_json=None, model=None):
        import re

        from app.llm.base import TokenUsage

        if schema_json and "article_markdown" in schema_json:
            self.compositions += 1
        if schema_json and '"publishable"' in schema_json:
            self.reviews += 1
            if self.reviews == 1:
                payload = {
                    "publishable": False,
                    "required_corrections": ["Remove the unsupported synthetic claim."],
                    "clusters_checked": re.findall(r'"record_id":\s*"([^"]+)"', prompt),
                }
                return json.dumps(payload), TokenUsage(1, 1)
        return await super()._complete_text(system, prompt, max_tokens, schema_json, model)


class _NotRetryable(RuntimeError):
    retryable = False


class TestCli:
    async def test_replay_briefs_command_is_registered(self, app_settings):
        from app.cli import build_parser

        args = build_parser().parse_args(["replay-briefs", "--mock", "--days", "3"])
        assert args.days == 3 and args.mock is True
        defaults = build_parser().parse_args(["replay-briefs"])
        assert defaults.days == 5 and defaults.mock is False

    def test_cli_mock_replay_prints_report(self, app_settings, capsys):
        import asyncio

        from app.cli import cmd_replay_briefs

        asyncio.run(_seed(app_settings))
        code = cmd_replay_briefs(argparse.Namespace(days=5, mock=True))
        out = capsys.readouterr().out
        assert code == 0
        assert "Summary:" in out and "replay-" in out

    def test_cli_with_nothing_to_replay_fails(self, app_settings, capsys):
        from app.cli import cmd_replay_briefs

        assert cmd_replay_briefs(argparse.Namespace(days=5, mock=True)) == 1


def _hold_run_lock(app_settings) -> Path:
    """A lock file owned by this (live) process: a production run in flight."""
    import os
    from datetime import UTC, datetime

    lock_dir = app_settings.resolve(app_settings.lock_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    path = lock_dir / "daily-run.lock"
    path.write_text(
        json.dumps({"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()}),
        encoding="utf-8",
    )
    return path


class TestGuards:
    """Replay is a pre-ship check: bounded, never alongside a production run,
    and honest about what it costs and what it skips."""

    async def test_days_above_the_cap_are_refused(self, app_settings):
        import pytest

        from app.quality.replay import MAX_REPLAY_DAYS, ReplayRefused

        assert MAX_REPLAY_DAYS == 10
        with pytest.raises(ReplayRefused, match="at most 10"):
            await run_replay(app_settings, MockProvider(), days=11)

    def test_cli_rejects_too_many_days_with_a_clear_message(self, app_settings, capsys):
        from app.cli import cmd_replay_briefs

        code = cmd_replay_briefs(argparse.Namespace(days=30, mock=True))
        out = capsys.readouterr().out
        assert code == 1
        assert "REPLAY NOT RUN" in out and "at most 10" in out
        reports = app_settings.resolve(app_settings.reports_dir)
        assert not list(reports.glob("replay-*.md")) if reports.exists() else True

    async def test_refused_while_the_production_run_lock_is_held(self, app_settings):
        import pytest

        from app.quality.replay import ReplayRefused

        await _seed(app_settings)
        lock = _hold_run_lock(app_settings)
        try:
            with pytest.raises(ReplayRefused, match="daily run is in progress"):
                await run_replay(app_settings, MockProvider(), days=1)
        finally:
            lock.unlink(missing_ok=True)
        reports = app_settings.resolve(app_settings.reports_dir)
        assert not list(reports.glob("replay-*.md"))

    def test_cli_refuses_while_locked(self, app_settings, capsys):
        from app.cli import cmd_replay_briefs

        lock = _hold_run_lock(app_settings)
        try:
            code = cmd_replay_briefs(argparse.Namespace(days=2, mock=True))
        finally:
            lock.unlink(missing_ok=True)
        assert code == 1
        assert "daily run is in progress" in capsys.readouterr().out

    def test_cli_prints_a_cost_note_before_a_live_run(self, app_settings, capsys, monkeypatch):
        import app.llm as llm
        from app.cli import cmd_replay_briefs

        # "Live" provider stand-in: the CLI must announce the cost first.
        monkeypatch.setattr(llm, "get_provider", lambda _settings: MockProvider())
        cmd_replay_briefs(argparse.Namespace(days=3, mock=False))
        out = capsys.readouterr().out
        assert "Cost note" in out and "uncached" in out
        cmd_replay_briefs(argparse.Namespace(days=3, mock=True))
        assert "Cost note" not in capsys.readouterr().out

    def test_cost_note_scales_with_days(self, app_settings):
        from app.quality.replay import cost_note

        one = cost_note(MockProvider(), app_settings, days=1)
        ten = cost_note(MockProvider(), app_settings, days=10)
        assert "1 day" in one and "10 days" in ten

    async def test_report_states_that_fidelity_is_not_rerun(self, app_settings):
        await _seed(app_settings)
        result = await run_replay(app_settings, MockProvider(), days=1)
        assert "fidelity" in result.text.lower()
