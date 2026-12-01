"""Scheduled-runner reliability: catch-up skip, bounded retries with
backoff, overlap safety, crash visibility, and timing telemetry."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.domain.enums import BriefingStatus, RunStatus
from app.scheduler.production import already_completed_today, run_scheduled


@dataclass
class FakeOutcome:
    status: RunStatus
    briefing_status: BriefingStatus | None = None


@dataclass
class Script:
    """Injectable run_fn returning scripted outcomes per attempt."""

    results: list[object]
    calls: list[bool] = field(default_factory=list)  # resume flags seen

    def __call__(self, resume: bool = False) -> object:
        self.calls.append(resume)
        result = self.results[len(self.calls) - 1]
        if isinstance(result, Exception):
            raise result
        return result


def _today(settings) -> str:
    """Today as the scheduler computes it: in APP_TIMEZONE, not the host's
    clock. CI runners are on UTC; after 6 p.m. Central the two dates differ."""
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo(settings.app_timezone)).strftime("%Y-%m-%d")


def _run(settings, script, **kwargs):
    sleeps: list[float] = []
    report = run_scheduled(
        settings,
        trigger=kwargs.pop("trigger", "scheduled"),
        run_fn=script,
        sleep_fn=sleeps.append,
        preflight_fn=lambda s: "authenticated",
        **kwargs,
    )
    return report, sleeps


class TestRetries:
    def test_success_first_try_no_retry(self, app_settings):
        script = Script([FakeOutcome(RunStatus.COMPLETED, BriefingStatus.PUBLISHED)])
        report, sleeps = _run(app_settings, script)
        assert report.retry_count == 0
        assert script.calls == [False]
        assert sleeps == []

    def test_crash_then_success_retries_with_resume(self, app_settings):
        script = Script([RuntimeError("browser died"), FakeOutcome(RunStatus.COMPLETED, None)])
        report, sleeps = _run(app_settings, script)
        assert report.retry_count == 1
        assert script.calls == [False, True]  # retry resumes, never recollects blind
        assert sleeps == [5 * 60]

    def test_failed_outcome_retries_with_backoff_doubling(self, app_settings):
        script = Script(
            [
                FakeOutcome(RunStatus.FAILED),
                FakeOutcome(RunStatus.FAILED),
                FakeOutcome(RunStatus.COMPLETED, BriefingStatus.PUBLISHED),
            ]
        )
        report, sleeps = _run(app_settings, script)
        assert report.retry_count == 2
        assert sleeps == [5 * 60, 10 * 60]

    def test_draft_review_is_terminal_never_retried(self, app_settings):
        script = Script(
            [FakeOutcome(RunStatus.COMPLETED_WITH_WARNINGS, BriefingStatus.DRAFT_REVIEW_REQUIRED)]
        )
        report, sleeps = _run(app_settings, script)
        assert report.retry_count == 0
        assert sleeps == []

    def test_all_attempts_crash_alerts_not_unwinds(self, app_settings, monkeypatch):
        import app.scheduler.alerts as alerts

        monkeypatch.setattr(alerts, "_toast", lambda *a: False)
        script = Script([RuntimeError("x"), RuntimeError("y"), RuntimeError("z")])
        report, _sleeps = _run(app_settings, script)
        assert report.outcome is None
        assert report.retry_count == 2
        assert report.completed_at  # the paper trail survived the crashes
        alert_files = list(app_settings.resolve(app_settings.alerts_dir).glob("alert-*-failed.txt"))
        assert alert_files

    def test_final_failed_outcome_alerts(self, app_settings, monkeypatch):
        import app.scheduler.alerts as alerts

        monkeypatch.setattr(alerts, "_toast", lambda *a: False)
        script = Script([FakeOutcome(RunStatus.FAILED)] * 3)
        report, _ = _run(app_settings, script)
        assert getattr(report.outcome, "status", None) == RunStatus.FAILED
        assert list(app_settings.resolve(app_settings.alerts_dir).glob("alert-*-failed.txt"))


class TestCatchUpAndOverlap:
    def test_skips_when_already_completed(self, app_settings):
        from app.database import models as db
        from app.database.engine import session_scope

        today = report_date = _today(app_settings)
        reports_dir = app_settings.resolve(app_settings.reports_dir)
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / f"dimon-run-{report_date}.md").write_text("# report", encoding="utf-8")
        with session_scope() as session:
            session.add(db.Briefing(briefing_date=today))
        assert already_completed_today(app_settings)

        script = Script([FakeOutcome(RunStatus.COMPLETED)])
        report, _ = _run(app_settings, script, trigger="logon")
        assert report.skipped
        assert script.calls == []  # nothing re-ran

    def test_failed_morning_is_not_completed(self, app_settings):
        # Report exists but no briefing row: the catch-up trigger must rerun.
        today = _today(app_settings)
        reports_dir = app_settings.resolve(app_settings.reports_dir)
        reports_dir.mkdir(parents=True, exist_ok=True)
        (reports_dir / f"dimon-run-{today}.md").write_text("# report", encoding="utf-8")
        assert not already_completed_today(app_settings)

    def test_active_lock_skips_without_duplicate(self, app_settings):
        import json
        import os
        from datetime import UTC, datetime

        from app.scheduler.lock import _lock_path

        path = _lock_path()
        path.write_text(
            json.dumps({"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()})
        )
        try:
            script = Script([FakeOutcome(RunStatus.COMPLETED)])
            report, _ = _run(app_settings, script)
            assert report.skipped
            assert "no duplicate" in report.skipped_reason
            assert script.calls == []
        finally:
            path.unlink(missing_ok=True)


class TestTimingTelemetry:
    def test_timing_section_appended_to_run_report(self, app_settings):

        today = _today(app_settings)
        reports_dir = app_settings.resolve(app_settings.reports_dir)
        reports_dir.mkdir(parents=True, exist_ok=True)
        report_path = reports_dir / f"dimon-run-{today}.md"
        report_path.write_text("# Run report\n", encoding="utf-8")

        script = Script([FakeOutcome(RunStatus.COMPLETED, BriefingStatus.PUBLISHED)])
        run_report, _ = _run(app_settings, script)
        text = report_path.read_text(encoding="utf-8")
        assert "## Scheduler timing" in text
        assert "- Trigger: scheduled" in text
        assert "- Retries: 0" in text
        assert "- Auth preflight: authenticated" in text
        assert "- Final status: completed / brief PUBLISHED" in text
        assert run_report.attempt_starts  # collection snapshot times recorded
