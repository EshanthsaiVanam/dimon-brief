"""Watchdog classification and alert channels — a silently skipped morning
run is not acceptable; every state is named and recorded."""

from __future__ import annotations

from datetime import UTC, datetime

from app.scheduler.lock import LockState
from app.scheduler.watchdog import ALERT_KINDS, classify_morning

NO_LOCK = LockState(exists=False)
LIVE_LOCK = LockState(exists=True, pid=1234, started_at=datetime.now(UTC), owner_alive=True)
DEAD_LOCK = LockState(exists=True, pid=1234, started_at=datetime.now(UTC), owner_alive=False)


class TestClassifyMorning:
    def test_never_started(self):
        v = classify_morning(
            report_exists=False, lock=NO_LOCK, run_status=None, briefing_status=None
        )
        assert v.kind == "never_started"
        assert "never started" in v.message

    def test_started_but_died_without_report(self):
        v = classify_morning(
            report_exists=False, lock=DEAD_LOCK, run_status="running", briefing_status=None
        )
        assert v.kind == "failed"
        assert "died mid-flight" in v.message

    def test_completed_failed_with_report(self):
        v = classify_morning(
            report_exists=True, lock=NO_LOCK, run_status="failed", briefing_status=None
        )
        assert v.kind == "failed"

    def test_still_running_records_without_duplicate(self):
        v = classify_morning(
            report_exists=False, lock=LIVE_LOCK, run_status="running", briefing_status=None
        )
        assert v.kind == "still_running"
        assert "no duplicate" in v.message

    def test_draft_review_distinguished(self):
        v = classify_morning(
            report_exists=True,
            lock=NO_LOCK,
            run_status="completed_with_warnings",
            briefing_status="DRAFT_REVIEW_REQUIRED",
        )
        assert v.kind == "draft_review"
        assert "manual review" in v.message

    def test_published_ok(self):
        v = classify_morning(
            report_exists=True,
            lock=NO_LOCK,
            run_status="completed",
            briefing_status="PUBLISHED",
        )
        assert v.kind == "ok"

    def test_alert_kinds_cover_every_unacceptable_state(self):
        assert {"never_started", "failed", "draft_review"} == ALERT_KINDS


class TestAlertChannels:
    def test_alert_file_always_written(self, app_settings, monkeypatch):
        import app.scheduler.alerts as alerts

        monkeypatch.setattr(alerts, "_toast", lambda *a: False)  # decorative channel down
        path = alerts.emit_alert("never_started", "morning run: never_started", "details here")
        assert path.exists()
        text = path.read_text(encoding="utf-8")
        assert "KIND: never_started" in text
        assert "details here" in text

    def test_status_line_appended_not_alerted(self, app_settings):
        from app.scheduler.alerts import record_status

        record_status("still_running", "delayed but alive")
        record_status("ok", "completed")
        logs = list(app_settings.resolve(app_settings.alerts_dir).glob("watchdog-*.log"))
        assert len(logs) == 1
        content = logs[0].read_text(encoding="utf-8")
        assert "[still_running] delayed but alive" in content
        assert "[ok] completed" in content


class TestRunWatchdogIntegration:
    def test_never_started_emits_alert_file(self, app_settings, monkeypatch):
        import app.scheduler.alerts as alerts
        from app.scheduler.watchdog import run_watchdog

        monkeypatch.setattr(alerts, "_toast", lambda *a: False)
        verdict = run_watchdog(app_settings)
        assert verdict.kind == "never_started"
        assert list(app_settings.resolve(app_settings.alerts_dir).glob("alert-*-never_started.txt"))


class TestQualityAlert:
    """The scorecard's out-of-range numbers reach the user, once a day."""

    def _save(self, app_settings, **overrides):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from app.quality.scorecard import compute_scorecard, save_scorecard

        today = datetime.now(ZoneInfo(app_settings.app_timezone)).strftime("%Y-%m-%d")
        args = {
            "briefing_date": today,
            "status": "PUBLISHED",
            "markdown": "# brief",
            "words": 3500,
            "stories_covered": 10,
            "sources": [],
            "url_sources": {},
            "review_rounds": 1,
            "grounding_flags": 0,
            "duration_seconds": None,
        }
        args.update(overrides)
        save_scorecard(app_settings.resolve(app_settings.reports_dir), compute_scorecard(**args))

    def test_breaches_are_alerted_once(self, app_settings, monkeypatch):
        import app.scheduler.alerts as alerts
        from app.scheduler.watchdog import check_quality

        monkeypatch.setattr(alerts, "_toast", lambda *a: False)
        self._save(app_settings, words=4327, review_rounds=3)
        assert check_quality(app_settings) is not None
        assert check_quality(app_settings) is None  # once a day
        (alert,) = app_settings.resolve(app_settings.alerts_dir).glob("alert-*-quality.txt")
        text = alert.read_text(encoding="utf-8")
        assert "4327 words" in text and "3 review rounds" in text

    def test_in_range_and_missing_scorecards_stay_quiet(self, app_settings):
        from app.scheduler.watchdog import check_quality

        assert check_quality(app_settings) is None  # no scorecard yet
        self._save(app_settings)
        assert check_quality(app_settings) is None

    def test_a_draft_alone_is_left_to_the_draft_alert(self, app_settings):
        # "not published" is already the draft_review alert; no duplicate.
        from app.scheduler.watchdog import check_quality

        self._save(app_settings, status="DRAFT_REVIEW_REQUIRED")
        assert check_quality(app_settings) is None


class TestQualityCheckNeverCrashesWatchdog:
    def test_quality_failure_is_logged_and_verdict_returned(self, app_settings, monkeypatch):
        import app.scheduler.alerts as alerts
        import app.scheduler.watchdog as watchdog

        def boom(_settings):
            raise ValueError("corrupt scorecard history")

        warnings: list[str] = []

        class RecordingLogger:
            def warning(self, message: str, *args: object) -> None:
                warnings.append(message % args)

        monkeypatch.setattr(alerts, "_toast", lambda *a: False)
        monkeypatch.setattr(watchdog, "check_quality", boom)
        monkeypatch.setattr(watchdog, "logger", RecordingLogger())
        verdict = watchdog.run_watchdog(app_settings)
        assert verdict.kind == "never_started"  # the primary verdict still stands
        assert any("quality check failed" in m and "ValueError" in m for m in warnings)
        assert all("corrupt scorecard history" not in m for m in warnings)
