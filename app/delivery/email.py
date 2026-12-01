"""Optional email delivery of the daily brief.

Disabled unless ENABLE_EMAIL=true and SMTP settings are present. Notifications
never include credentials, cookies, full article text, or debug internals.
EMAIL_TO accepts a comma-separated list of recipients.
"""

from __future__ import annotations

import logging
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

from app.config import Settings, get_settings
from app.domain.enums import BriefingStatus, RunStatus
from app.security.redaction import redact

logger = logging.getLogger(__name__)


def recipient_list(settings: Settings) -> list[str]:
    """EMAIL_TO parsed as a comma-separated list of addresses."""
    return [address.strip() for address in settings.email_to.split(",") if address.strip()]


def send_email(
    subject: str,
    html_body: str,
    settings: Settings | None = None,
    *,
    recipients: list[str] | None = None,
) -> bool:
    settings = settings or get_settings()
    if not settings.enable_email:
        return False
    if recipients is None:
        recipients = recipient_list(settings)
    if not (settings.smtp_host and settings.email_from and recipients):
        logger.warning("email enabled but SMTP settings are incomplete; skipping send")
        return False

    message = MIMEMultipart("alternative")
    message["Subject"] = redact(subject)
    message["From"] = settings.email_from
    message["To"] = ", ".join(recipients)
    message.attach(MIMEText(redact(html_body), "html", "utf-8"))

    try:
        with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=30) as server:
            if settings.smtp_starttls:
                server.starttls()
            if settings.smtp_username:
                server.login(settings.smtp_username, settings.smtp_password.get_secret_value())
            server.sendmail(settings.email_from, recipients, message.as_string())
        logger.info("email sent to %d recipient(s): %s", len(recipients), redact(subject))
        return True
    except Exception as exc:
        logger.warning("email delivery failed: %s", type(exc).__name__)
        return False


def maybe_send_brief_email(outcome: object) -> None:
    """Deliver the run's result by email when email is configured.

    Published briefs go out in full as the newsletter; drafts and failures
    send a short notification only — a DRAFT is never emailed as if it were
    a published edition.
    """
    from app.pipeline import RunOutcome

    if not isinstance(outcome, RunOutcome):
        return
    settings = get_settings()

    # Website mirror first: independent of email, tolerant of site outages.
    if outcome.status != RunStatus.FAILED and outcome.briefing_status in (
        BriefingStatus.PUBLISHED,
        BriefingStatus.PUBLISHED_DEGRADED,
    ):
        from app.delivery.web_publish import publish_brief_to_web

        web_result = publish_brief_to_web(settings=settings)
        if not web_result.sent and settings.enable_web_publish:
            logger.warning("website publish skipped: %s", web_result.reason)

    if not settings.enable_email:
        return

    if outcome.status == RunStatus.FAILED:
        send_email(
            "Dimon Brief: daily run FAILED",
            "<p>The daily run failed. Check the dashboard Runs page for safe logs.</p>",
            settings,
        )
        return

    if outcome.briefing_status in (
        BriefingStatus.PUBLISHED,
        BriefingStatus.PUBLISHED_DEGRADED,
    ):
        from app.delivery.brief_email import send_brief_newsletter

        result = send_brief_newsletter(settings=settings)
        if result.sent:
            return
        logger.warning("full-brief email not sent (%s); sending notification", result.reason)

    parts = ["<p>Your Dimon Brief is ready.</p>"]
    if outcome.briefing_status == BriefingStatus.DRAFT_REVIEW_REQUIRED:
        parts.append(
            "<p><b>The brief needs manual review before release — it was NOT "
            "published. Open the dashboard to review it.</b></p>"
        )
    if outcome.failed_sources:
        pretty = ", ".join(outcome.failed_sources)
        parts.append(
            f"<p>Sources not processed: {pretty}. If authentication expired, run "
            "<code>python -m app.cli auth-init</code>.</p>"
        )
    parts.append(
        f"<p>{outcome.article_count} articles, {outcome.cluster_count} clusters. "
        f"Open the dashboard to read it.</p>"
    )
    send_email("Dimon Brief is ready", "".join(parts), settings)
