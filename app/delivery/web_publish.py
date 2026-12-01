"""Push published briefs to the reader website and pull its subscriber list.

The website (web/ — a Vercel project) is a passive mirror: it receives the
finished HTML over an authenticated upload endpoint and stores nothing else.
The same publication gates apply as for email — a DRAFT is only ever pushed
with an explicit opt-in, and then it carries the DRAFT banner.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import httpx

from app.config import Settings, get_settings
from app.delivery.newsletter import render_newsletter_html

logger = logging.getLogger(__name__)

_TIMEOUT = 30.0


@dataclass(frozen=True)
class WebPublishResult:
    sent: bool
    reason: str


def _client_config(settings: Settings) -> tuple[str, dict[str, str]] | None:
    if not settings.enable_web_publish:
        return None
    url = settings.web_publish_url.rstrip("/")
    token = settings.web_upload_token.get_secret_value()
    if not (url.startswith("https://") and token):
        logger.warning("web publish enabled but URL/token incomplete or not https")
        return None
    return url, {"Authorization": f"Bearer {token}"}


def publish_brief_to_web(
    briefing_date: str | None = None,
    *,
    allow_draft: bool = False,
    settings: Settings | None = None,
) -> WebPublishResult:
    """Upload the date's brief (default: today) to the website."""
    from datetime import date as date_cls

    from app.delivery.brief_email import _PUBLISHED_STATUSES, load_brief_markdown

    settings = settings or get_settings()
    config = _client_config(settings)
    if config is None:
        return WebPublishResult(False, "web publish disabled or not configured")
    url, headers = config

    briefing_date = briefing_date or date_cls.today().isoformat()
    loaded = load_brief_markdown(briefing_date)
    if loaded is None:
        return WebPublishResult(False, f"no brief found for {briefing_date}")
    markdown_text, status = loaded

    is_published = status in _PUBLISHED_STATUSES
    if not is_published and not allow_draft:
        return WebPublishResult(
            False,
            f"brief status is {status}; not publishing an unpublished brief to the site",
        )

    html = render_newsletter_html(markdown_text, draft=not is_published)
    try:
        response = httpx.post(
            f"{url}/api/upload",
            headers=headers,
            json={"date": briefing_date, "html": html},
            timeout=_TIMEOUT,
        )
    except httpx.HTTPError as exc:
        logger.warning("web publish failed: %s", type(exc).__name__)
        return WebPublishResult(False, f"upload request failed ({type(exc).__name__})")
    if response.status_code != 200:
        logger.warning("web publish rejected: HTTP %d", response.status_code)
        return WebPublishResult(False, f"site rejected upload (HTTP {response.status_code})")
    logger.info("brief %s published to website", briefing_date)
    return WebPublishResult(True, f"uploaded ({status})")


def fetch_web_subscribers(settings: Settings | None = None) -> list[str]:
    """Subscriber emails collected by the website's sign-up form.

    Failures return an empty list — email delivery to the locally configured
    EMAIL_TO list must never depend on the website being reachable.
    """
    settings = settings or get_settings()
    config = _client_config(settings)
    if config is None:
        return []
    url, headers = config
    try:
        response = httpx.get(f"{url}/api/subscribers", headers=headers, timeout=_TIMEOUT)
        response.raise_for_status()
        emails = response.json().get("emails", [])
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("could not fetch web subscribers: %s", type(exc).__name__)
        return []
    return [e for e in emails if isinstance(e, str) and "@" in e]
