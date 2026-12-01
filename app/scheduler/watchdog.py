"""Morning-run watchdog — a silently skipped run is not acceptable.

Scheduled ~30 minutes after the daily run (and again at logon after missed
wake-ups), it classifies the day into exactly one state and records it:

- ``never_started``: no run report, no live run lock, no run row  → ALERT
- ``failed``:        a run started but died without a report      → ALERT
- ``draft_review``:  run completed as DRAFT_REVIEW_REQUIRED       → ALERT
                     (informational — manual release expected)
- ``still_running``: a live lock exists                           → recorded
- ``ok``:            run completed and published                  → recorded
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import Settings, get_settings
from app.scheduler.alerts import emit_alert, emit_alert_once, record_status
from app.scheduler.lock import LockState, inspect_run_lock

logger = logging.getLogger(__name__)

ALERT_KINDS = frozenset({"never_started", "failed", "draft_review"})


@dataclass
class WatchdogVerdict:
    kind: str
    message: str


def classify_morning(
    report_exists: bool,
    lock: LockState,
    run_status: str | None,
    briefing_status: str | None,
) -> WatchdogVerdict:
    """Pure classification — every terminal and pending state is named."""
    if lock.active:
        return WatchdogVerdict(
            "still_running",
            f"a daily run is active (pid {lock.pid}, started {lock.started_at}); "
            "delayed but alive — no duplicate will be started",
        )
    if report_exists:
        if briefing_status == "DRAFT_REVIEW_REQUIRED":
            return WatchdogVerdict(
                "draft_review",
                "today's run completed as DRAFT_REVIEW_REQUIRED — the brief exists "
                "and awaits manual review/release (see the run report for blockers)",
            )
        if run_status == "failed":
            return WatchdogVerdict(
                "failed",
                "today's run wrote a report but finished FAILED — read the run "
                "report and logs, then rerun `run-scheduled` or `run-daily`",
            )
        return WatchdogVerdict("ok", f"today's run completed ({run_status or 'status unknown'})")
    if run_status is not None:
        return WatchdogVerdict(
            "failed",
            f"a run started today (status: {run_status}) but produced no run "
            "report and no live process holds the lock — it died mid-flight; "
            "check logs, then rerun",
        )
    return WatchdogVerdict(
        "never_started",
        "no run report, no active run, and no run row exist for today — the "
        "scheduled task never started; run `run-scheduled` manually and check "
        "Task Scheduler history",
    )


def _todays_db_state(today: str) -> tuple[str | None, str | None]:
    """(latest run status, latest briefing status) for *today*, or Nones."""
    from sqlalchemy import select

    from app.database import models as db
    from app.database.engine import init_database, session_scope

    init_database()
    with session_scope() as session:
        run = session.scalars(
            select(db.CollectionRun)
            .where(db.CollectionRun.run_date == today)
            .order_by(db.CollectionRun.id.desc())
        ).first()
        brief = session.scalars(
            select(db.Briefing).where(db.Briefing.briefing_date == today)
        ).first()
        return (run.status if run else None, brief.status if brief else None)


def run_watchdog(settings: Settings | None = None) -> WatchdogVerdict:
    settings = settings or get_settings()
    today = datetime.now(ZoneInfo(settings.app_timezone)).strftime("%Y-%m-%d")
    report_exists = (settings.resolve(settings.reports_dir) / f"dimon-run-{today}.md").exists()
    lock = inspect_run_lock()
    run_status, briefing_status = _todays_db_state(today)

    verdict = classify_morning(report_exists, lock, run_status, briefing_status)
    if verdict.kind in ALERT_KINDS:
        emit_alert(verdict.kind, f"morning run: {verdict.kind}", verdict.message, settings)
    else:
        record_status(verdict.kind, verdict.message, settings)
    # Secondary check: the morning verdict above is already recorded, and a
    # bad scorecard file must never crash the safety net after it.
    try:
        check_quality(settings)
    except Exception as exc:
        logger.warning("watchdog quality check failed: %s", type(exc).__name__)
    return verdict


def check_quality(settings: Settings) -> Path | None:
    """Alert (once a day) when today's scorecard is out of range.

    "Not published" is left to the draft_review alert above — this one is
    about the numbers: length, story count, per-paper citations, review
    rounds, leftover ungrounded specifics.
    """
    from app.quality.scorecard import load_scorecard

    today = datetime.now(ZoneInfo(settings.app_timezone)).strftime("%Y-%m-%d")
    card = load_scorecard(settings.resolve(settings.reports_dir), today)
    if card is None:
        return None
    breaches = [b for b in card.breaches if not b.startswith("brief not published")]
    if not breaches:
        return None
    return emit_alert_once(
        "quality",
        f"brief quality out of range ({len(breaches)})",
        "; ".join(breaches),
        settings,
    )
