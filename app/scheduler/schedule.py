"""APScheduler wiring: daily pipeline run + hourly retention purge."""

from __future__ import annotations

import asyncio
import logging

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from app.config import get_settings
from app.scheduler.lock import RunLockedError, acquire_run_lock

logger = logging.getLogger(__name__)


def _run_daily_job() -> None:
    from app.delivery.email import maybe_send_brief_email
    from app.pipeline import purge_expired_content, run_daily

    try:
        with acquire_run_lock():
            outcome = asyncio.run(run_daily(synthetic=False))
            purge_expired_content()
            maybe_send_brief_email(outcome)
    except RunLockedError as exc:
        logger.warning("scheduled run skipped: %s", exc)
    except Exception:
        logger.exception("scheduled daily run failed")


def _purge_job() -> None:
    from app.pipeline import purge_expired_content

    try:
        purge_expired_content()
    except Exception:
        logger.exception("retention purge failed")


def build_scheduler() -> BackgroundScheduler:
    settings = get_settings()
    hh, mm = settings.daily_run_time.split(":")
    scheduler = BackgroundScheduler(timezone=settings.app_timezone)
    scheduler.add_job(
        _run_daily_job,
        CronTrigger(hour=int(hh), minute=int(mm), timezone=settings.app_timezone),
        id="daily-brief",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(_purge_job, CronTrigger(minute=15), id="retention-purge", coalesce=True)
    return scheduler
