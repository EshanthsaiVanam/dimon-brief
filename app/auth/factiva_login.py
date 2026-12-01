"""Factiva sign-in flow through UT Austin's EZproxy.

The user drives every authentication step: this module opens the UT Libraries
database page, clicks the Factiva access link (by visible text / accessible
label), then *waits* while the user completes UT SSO and approves Duo. It
never fills credentials, never approves Duo, and never bypasses a challenge.

Success is defined precisely: the browser must end up on a Factiva page served
through ``ezproxy.lib.utexas.edu``. If EZproxy drops us somewhere else on that
host, we navigate to the configured Factiva home once.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from dataclasses import dataclass

from app.collectors.factiva_parser import (
    find_database_access_links,
    is_ezproxy_factiva_url,
    is_factiva_home_url,
)
from app.config import Settings

logger = logging.getLogger(__name__)

# Playwright text selectors, tried in order. Visible text and accessible
# labels only — no generated CSS classes.
ACCESS_LINK_SELECTORS: tuple[str, ...] = (
    "a:has-text('Access Factiva')",
    "a:has-text('Connect to Factiva')",
    "a:has-text('Factiva')",
    "[aria-label*='Factiva' i]",
    "a[href*='factiva']",
    "a[href*='ezproxy.lib.utexas.edu']",
)

# How long to wait for the user to finish UT SSO + Duo before giving up.
SSO_WAIT_SECONDS = 600.0
_POLL_SECONDS = 2.0


@dataclass
class FactivaLoginResult:
    ok: bool
    final_url: str = ""
    message: str = ""


def choose_access_link(html: str, base_url: str) -> str:
    """Best Factiva access href on a UT Libraries database page ('' if none)."""
    links = find_database_access_links(html, base_url=base_url)
    return links[0][1] if links else ""


async def click_factiva_access_link(page, base_url: str) -> bool:
    """Click the Factiva link on the UT database page.

    Tries accessible/text selectors first, then falls back to navigating to
    the best href parsed out of the page. Returns True if something was
    actioned — the user still completes SSO themselves.
    """
    for selector in ACCESS_LINK_SELECTORS:
        with contextlib.suppress(Exception):
            element = await page.query_selector(selector)
            if element is not None and await element.is_visible():
                await element.click()
                logger.info("clicked Factiva access link via %s", selector)
                return True

    with contextlib.suppress(Exception):
        href = choose_access_link(await page.content(), base_url)
        if href:
            await page.goto(href, wait_until="domcontentloaded", timeout=45_000)
            logger.info("followed parsed Factiva access link")
            return True
    return False


async def wait_for_factiva_session(
    page, timeout_seconds: float = SSO_WAIT_SECONDS
) -> FactivaLoginResult:
    """Poll until the browser reaches Factiva via EZproxy.

    Pure waiting: UT SSO and Duo are completed by the user in the visible
    window. Returns as soon as the authenticated host is reached.
    """
    deadline = time.monotonic() + timeout_seconds
    last_url = ""
    while time.monotonic() < deadline:
        with contextlib.suppress(Exception):
            last_url = page.url
            if is_ezproxy_factiva_url(last_url):
                return FactivaLoginResult(
                    ok=True, final_url=last_url, message="Factiva reached through EZproxy"
                )
        await asyncio.sleep(_POLL_SECONDS)
    return FactivaLoginResult(
        ok=False,
        final_url=last_url,
        message=(
            "Timed out waiting for the Factiva session. Complete UT sign-in and Duo "
            "in the browser window, then run auth-init again."
        ),
    )


async def ensure_newsstand(page, start_url: str) -> str:
    """Navigate to the Factiva home/Newsstand if EZproxy landed elsewhere."""
    with contextlib.suppress(Exception):
        if is_factiva_home_url(page.url):
            return str(page.url)
    with contextlib.suppress(Exception):
        await page.goto(start_url, wait_until="domcontentloaded", timeout=60_000)
        with contextlib.suppress(Exception):
            await page.wait_for_load_state("networkidle", timeout=10_000)
        return str(page.url)
    return ""


async def run_factiva_login(page, settings: Settings) -> FactivaLoginResult:
    """Full flow: UT database page → Factiva link → (user does SSO+Duo) →
    Factiva home through EZproxy."""
    entry_url = settings.factiva_entry_url
    print(f"Opening the UT Libraries database page:\n  {entry_url}")
    try:
        await page.goto(entry_url, wait_until="domcontentloaded", timeout=60_000)
    except Exception as exc:
        return FactivaLoginResult(
            ok=False,
            message=f"Could not open the UT Libraries page ({type(exc).__name__}). "
            "Open it manually in the browser window.",
        )

    clicked = await click_factiva_access_link(page, entry_url)
    if clicked:
        print("Clicked the Factiva access link. Complete UT sign-in and approve Duo.")
    else:
        print(
            "Could not find the Factiva access link automatically — please click it\n"
            "yourself in the browser window, then complete UT sign-in and Duo."
        )

    print("Waiting for the Factiva session (up to 10 minutes)...")
    result = await wait_for_factiva_session(page)
    if not result.ok:
        return result

    final_url = await ensure_newsstand(page, settings.factiva_start_url)
    if final_url and is_ezproxy_factiva_url(final_url):
        return FactivaLoginResult(
            ok=True,
            final_url=final_url,
            message="Factiva Newsstand reached; session saved to the local profile.",
        )
    return FactivaLoginResult(
        ok=False,
        final_url=final_url or result.final_url,
        message=(
            "Reached Factiva but could not open the Newsstand page. Open it manually "
            f"({settings.factiva_start_url}) and confirm it loads."
        ),
    )
