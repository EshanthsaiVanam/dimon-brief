"""Scheduled production runner — a thin, reliable wrapper around run_daily.

Invoked by Windows Task Scheduler at the daily run time and again at logon
(the catch-up trigger). It adds exactly the reliability layer around the
existing pipeline, changing none of its caching, resume, review, or gate
behavior:

- catch-up semantics: exits quietly when today's run already produced a
  brief (the logon trigger fires on every logon);
- overlap safety: the run lock is held for the WHOLE attempt loop, so the
  watchdog sees "still running" during backoff waits and a second trigger
  cannot start a duplicate;
- bounded retries with backoff for crashes and FAILED outcomes (browser,
  network, Factiva, Claude CLI); completed-with-warnings outcomes —
  including DRAFT_REVIEW_REQUIRED — are terminal by design, never retried;
- an authentication preflight recorded (not fatal: collection performs the
  real sign-in and the gates disclose failures honestly);
- timing metadata appended to the run report: scheduled vs actual start,
  attempt starts (the collection snapshot times), completion, retries,
  final status;
- an alert when the day still ends FAILED — never a silent disappearance.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from app.config import Settings, get_settings
from app.scheduler.alerts import emit_alert, record_status
from app.scheduler.lock import RunLockedError, acquire_run_lock

logger = logging.getLogger(__name__)


@dataclass
class ScheduledRunReport:
    skipped: bool = False
    skipped_reason: str = ""
    outcome: object | None = None
    retry_count: int = 0
    scheduled_start: str = ""
    actual_start: str = ""
    attempt_starts: list[str] = field(default_factory=list)
    completed_at: str = ""
    auth_preflight: str = "not run"
    trigger: str = "manual"


def _now(settings: Settings) -> datetime:
    return datetime.now(ZoneInfo(settings.app_timezone))


def already_completed_today(settings: Settings) -> bool:
    """A run report AND a briefing row exist for today — nothing to redo.

    A FAILED earlier attempt without a brief does NOT count as completed:
    the catch-up trigger is exactly for finishing such mornings.
    """
    today = _now(settings).strftime("%Y-%m-%d")
    report = settings.resolve(settings.reports_dir) / f"dimon-run-{today}.md"
    if not report.exists():
        return False
    from sqlalchemy import select

    from app.database import models as db
    from app.database.engine import init_database, session_scope

    init_database()
    with session_scope() as session:
        brief = session.scalars(
            select(db.Briefing).where(db.Briefing.briefing_date == today)
        ).first()
        return brief is not None


def _auth_preflight(settings: Settings) -> str:
    """Best-effort Factiva session check, recorded but never fatal: the
    collection performs the real sign-in (with stored credentials) and the
    publication gates disclose authentication failures honestly."""
    try:
        from app.collectors.factiva_browser import PlaywrightFactivaSource
        from app.collectors.factiva_session import classify_session

        async def probe() -> str:
            source = PlaywrightFactivaSource(settings, headless=True)
            async with source:
                await source.open_start_page()
                verdict = classify_session(await source.page_observations())
                return verdict.status.value

        return asyncio.run(probe())
    except Exception as exc:
        return f"preflight error: {type(exc).__name__}"


def run_scheduled(
    settings: Settings | None = None,
    trigger: str = "manual",
    run_fn: Callable[..., object] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    preflight_fn: Callable[[Settings], str] | None = None,
) -> ScheduledRunReport:
    """Execute the production run with retries; injectable for tests."""
    from app.domain.enums import RunStatus

    settings = settings or get_settings()
    report = ScheduledRunReport(trigger=trigger)
    report.scheduled_start = f"{_now(settings):%Y-%m-%d} {settings.daily_run_time}"
    report.actual_start = f"{_now(settings):%Y-%m-%d %H:%M:%S}"

    if already_completed_today(settings):
        report.skipped = True
        report.skipped_reason = "today's run already produced a brief"
        record_status("catch_up_skip", f"{trigger} trigger: {report.skipped_reason}", settings)
        return report

    preflight = preflight_fn if preflight_fn is not None else _auth_preflight
    report.auth_preflight = preflight(settings)
    logger.info("scheduled run: auth preflight = %s", report.auth_preflight)

    if run_fn is None:

        def run_fn(resume: bool = False) -> object:
            from app.pipeline import run_daily

            return asyncio.run(run_daily(resume=resume))

    max_retries = max(0, settings.scheduler_max_retries)
    backoff_minutes = max(1, settings.scheduler_retry_backoff_minutes)
    try:
        with acquire_run_lock():
            attempt = 0
            while True:
                report.attempt_starts.append(f"{_now(settings):%Y-%m-%d %H:%M:%S}")
                try:
                    outcome = run_fn(resume=attempt > 0)
                    report.outcome = outcome
                    status = getattr(outcome, "status", None)
                    if status != RunStatus.FAILED:
                        break  # completed (possibly with warnings/draft) — terminal
                    logger.warning("scheduled run attempt %d finished FAILED", attempt + 1)
                except Exception:
                    logger.exception("scheduled run attempt %d crashed", attempt + 1)
                    if attempt >= max_retries:
                        # Fall through to timing + alert — a crash must be
                        # as visible as a FAILED status, never an unwind
                        # that skips the paper trail.
                        report.outcome = None
                        break
                if attempt >= max_retries:
                    break
                attempt += 1
                report.retry_count = attempt
                wait = backoff_minutes * (2 ** (attempt - 1)) * 60
                logger.info("retrying in %d minutes (attempt %d)", wait // 60, attempt + 1)
                sleep_fn(wait)
    except RunLockedError:
        report.skipped = True
        report.skipped_reason = "another run holds the lock — no duplicate started"
        record_status("overlap_skip", f"{trigger} trigger: {report.skipped_reason}", settings)
        return report
    finally:
        report.completed_at = f"{_now(settings):%Y-%m-%d %H:%M:%S}"

    _append_timing_section(settings, report)
    status = getattr(report.outcome, "status", None)
    if report.outcome is None or status == RunStatus.FAILED:
        emit_alert(
            "failed",
            "scheduled run FAILED after retries",
            f"final status: {getattr(status, 'value', 'crashed')} after "
            f"{report.retry_count} retry(ies); see logs and the run report",
            settings,
        )
    return report


def _append_timing_section(settings: Settings, report: ScheduledRunReport) -> None:
    """The run report is the paper trail; scheduling telemetry belongs in it."""
    today = _now(settings).strftime("%Y-%m-%d")
    path = settings.resolve(settings.reports_dir) / f"dimon-run-{today}.md"
    status = getattr(getattr(report.outcome, "status", None), "value", "crashed")
    brief_status = getattr(getattr(report.outcome, "briefing_status", None), "value", "none")
    lines = [
        "",
        "## Scheduler timing",
        "",
        f"- Trigger: {report.trigger}",
        f"- Scheduled start: {report.scheduled_start}",
        f"- Actual start: {report.actual_start}",
        f"- Collection attempt start(s): {'; '.join(report.attempt_starts)}",
        f"- Completed: {report.completed_at}",
        f"- Retries: {report.retry_count}",
        f"- Auth preflight: {report.auth_preflight}",
        f"- Final status: {status} / brief {brief_status}",
        "",
    ]
    try:
        with path.open("a", encoding="utf-8") as fh:
            fh.write("\n".join(lines))
    except OSError as exc:
        logger.warning("could not append timing to run report: %s", type(exc).__name__)
