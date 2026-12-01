"""Send the day's brief as a full newsletter email, gate-respecting.

Publication gates are authoritative: a DRAFT_REVIEW_REQUIRED brief is never
emailed as if published. It can be sent for manual review only with an
explicit allow_draft opt-in, and then always wears the DRAFT banner and a
[DRAFT] subject prefix.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date as date_cls
from pathlib import Path

from sqlalchemy import select

from app.config import Settings, get_settings
from app.delivery.email import recipient_list, send_email
from app.delivery.newsletter import newsletter_subject, render_newsletter_html
from app.domain.enums import BriefingStatus

logger = logging.getLogger(__name__)

_PUBLISHED_STATUSES = {
    BriefingStatus.PUBLISHED.value,
    BriefingStatus.PUBLISHED_DEGRADED.value,
}


@dataclass(frozen=True)
class BriefEmailResult:
    sent: bool
    reason: str


def load_brief_markdown(briefing_date: str) -> tuple[str, str] | None:
    """Return (markdown_text, status) for the date's brief, or None."""
    from app.database import models as db
    from app.database.engine import session_scope

    with session_scope() as session:
        row = session.scalar(select(db.Briefing).where(db.Briefing.briefing_date == briefing_date))
        if row is None or not row.markdown_path:
            return None
        path = Path(row.markdown_path)
        status = row.status
    if not path.exists():
        logger.warning("brief markdown missing on disk for %s", briefing_date)
        return None
    return path.read_text(encoding="utf-8"), status


def send_brief_newsletter(
    briefing_date: str | None = None,
    *,
    allow_draft: bool = False,
    settings: Settings | None = None,
) -> BriefEmailResult:
    """Render and email the brief for the given date (default: today)."""
    settings = settings or get_settings()
    if not settings.enable_email:
        return BriefEmailResult(False, "email disabled (ENABLE_EMAIL=false)")

    briefing_date = briefing_date or date_cls.today().isoformat()
    loaded = load_brief_markdown(briefing_date)
    if loaded is None:
        return BriefEmailResult(False, f"no brief found for {briefing_date}")
    markdown_text, status = loaded

    is_published = status in _PUBLISHED_STATUSES
    if not is_published and not allow_draft:
        return BriefEmailResult(
            False,
            f"brief status is {status}; not emailing an unpublished brief "
            "(pass allow_draft to send it for manual review)",
        )

    draft = not is_published
    footer_note = ""
    if status == BriefingStatus.PUBLISHED_DEGRADED.value:
        footer_note = "Published in degraded mode — see the disclosure inside the brief."
    html = render_newsletter_html(markdown_text, draft=draft, footer_note=footer_note)
    subject = newsletter_subject(markdown_text, draft=draft)

    recipients = _all_recipients(settings, include_subscribers=is_published)
    if send_email(subject, html, settings, recipients=recipients):
        return BriefEmailResult(True, f"sent to {len(recipients)} recipient(s) ({status})")
    return BriefEmailResult(False, "SMTP send failed or settings incomplete; see logs")


def _all_recipients(settings: Settings, *, include_subscribers: bool) -> list[str]:
    """EMAIL_TO plus the website's sign-up list (published sends only).

    Drafts go only to the locally configured owner addresses — subscribers
    signed up for the published edition, never for review copies.
    """
    recipients = recipient_list(settings)
    if include_subscribers and settings.enable_web_publish:
        from app.delivery.web_publish import fetch_web_subscribers

        for email in fetch_web_subscribers(settings):
            if email not in recipients:
                recipients.append(email)
    return recipients
