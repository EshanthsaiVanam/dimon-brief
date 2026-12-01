"""Interactive authentication initialization.

Launches a VISIBLE persistent-profile browser so the user signs in manually —
UT SSO, Duo, and each publication. Nothing is automated here on purpose:
no credential injection, no MFA automation, no challenge solving. The
authenticated state lives only in the local, git-ignored profile directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from app.config import get_settings

logger = logging.getLogger(__name__)

SOURCE_LOGIN_PAGES: dict[str, str] = {
    # Factiva is handled by its own guided flow (UT Libraries entry page →
    # EZproxy → Factiva); see app/auth/factiva_login.py. The URL here is only
    # a fallback for manual navigation.
    "ny_post": "https://nypost.com/account/login",
    # Direct publisher logins (only needed in direct_only ingestion mode).
    "washington_post": "https://www.washingtonpost.com/subscribe/signin/",
    "ny_times": "https://myaccount.nytimes.com/auth/login",
    "wsj": "https://accounts.wsj.com/login",
    "financial_times": "https://accounts.ft.com/login",
}

# Sources with a plain login page. Factiva is added separately because it
# needs the guided UT/EZproxy flow.
DEFAULT_AUTH_SOURCES = ("ny_post",)
FACTIVA_KEY = "factiva"

_INSTRUCTIONS = """
================================================================
 Dimon Brief — authentication initialization
================================================================
A browser window has opened using your persistent local profile
(data/browser-profile/ — never committed, never read by agents).

In that window, please:
  1. FACTIVA (primary source for WSJ, New York Times, Washington
     Post, and Financial Times): the UT Libraries database page
     opens and the Factiva link is clicked for you. Complete UT
     sign-in and approve Duo YOURSELF, then wait while the tool
     confirms the Factiva home page loaded through EZproxy.
  2. NEW YORK POST: sign in if you have an account.
  3. Leave any other tabs alone unless you use direct publisher
     access (advanced mode).

When you are done, CLOSE THE BROWSER WINDOW. Your sessions are
saved in the profile and will be reused by scheduled runs.
This tool never stores, reads, or transmits your UT EID,
password, or Duo codes, and never approves Duo for you.
================================================================
"""


_SNAPSHOT_INTERVAL_SECONDS = 15.0
_last_snapshot = 0.0


async def _snapshot_session(context: object, settings: object) -> None:
    """Periodically persist cookies while the browser is still open.

    Session cookies live only in memory, so waiting until close would lose
    exactly the EZproxy/Shibboleth cookies the next run needs.
    """
    global _last_snapshot
    import time

    from app.auth.session_state import save_state
    from app.config import Settings

    now = time.monotonic()
    if now - _last_snapshot < _SNAPSHOT_INTERVAL_SECONDS:
        return
    _last_snapshot = now
    if isinstance(settings, Settings):
        with contextlib.suppress(Exception):
            await save_state(context, settings)


async def run_auth_init(only_source: str | None = None) -> int:
    settings = get_settings()
    profile_dir = settings.resolve(settings.browser_profile_dir)
    profile_dir.mkdir(parents=True, exist_ok=True)

    from playwright.async_api import async_playwright

    print(_INSTRUCTIONS)
    known = {*SOURCE_LOGIN_PAGES, FACTIVA_KEY}
    if only_source:
        key = only_source.strip().lower()
        if key not in known:
            print(f"Unknown source '{only_source}'. Known: " + ", ".join(sorted(known)))
            return 1
        do_factiva = key == FACTIVA_KEY
        targets = {} if do_factiva else {key: SOURCE_LOGIN_PAGES[key]}
    else:
        do_factiva = settings.enable_factiva
        targets = {name: SOURCE_LOGIN_PAGES[name] for name in DEFAULT_AUTH_SOURCES}

    exit_code = 0
    async with async_playwright() as pw:
        context = await pw.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=False,  # always visible: the user drives sign-in
            viewport={"width": 1366, "height": 900},
        )

        if do_factiva:
            from app.auth.factiva_login import run_factiva_login

            page = context.pages[0] if context.pages else await context.new_page()
            result = await run_factiva_login(page, settings)
            print(("\n[ok] " if result.ok else "\n[!!] ") + result.message)
            if result.ok:
                # Capture the SSO/EZproxy session cookies immediately: they are
                # in-memory only and would be lost when the browser closes.
                from app.auth.session_state import (
                    load_cookies,
                    save_state,
                    summarize_cookies,
                )

                if await save_state(context, settings) is not None:
                    print(
                        f"     Session saved for scheduled runs ({summarize_cookies(load_cookies(settings))})."
                    )
                print(
                    "Factiva now covers Wall Street Journal, New York Times, "
                    "Washington Post, and Financial Times."
                )
            else:
                exit_code = 1

        for url in targets.values():
            page = await context.new_page()
            try:
                await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            except Exception:
                logger.warning("could not open login page (open it manually): %s", url)

        print("\nWhen you are finished, CLOSE THE BROWSER WINDOW to save the session...")
        with contextlib.suppress(Exception):
            while context.pages:
                # UT SSO and EZproxy issue session cookies, which Chromium
                # drops on close — snapshot them while the browser is open.
                await _snapshot_session(context, settings)
                await asyncio.sleep(1.0)
        with contextlib.suppress(Exception):
            await context.close()
    print("Authentication profile saved. Scheduled runs will reuse it.")
    if exit_code == 0:
        print("Verify with: python -m app.cli run-source factiva --dry-run")
    return exit_code
