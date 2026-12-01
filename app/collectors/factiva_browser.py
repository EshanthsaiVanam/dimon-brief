"""Factiva page access.

Newsstand needs interaction (choose a section, choose an edition date, follow
"View All"), not just URL fetches, so this module defines a narrow Protocol
that returns HTML for each step. The Playwright implementation drives the
user's existing authenticated profile; the fixture implementation lets every
parsing and selection path be tested offline.

Compliance: this only clicks the controls a signed-in user would click. It
never solves challenges, never injects credentials, never automates Duo, and
never touches Claude or publisher credentials.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from typing import Any, Protocol, runtime_checkable

from app.collectors.factiva_parser import is_saml_in_flight
from app.collectors.factiva_session import (
    PageObservation,
    SessionVerdict,
    classify_session,
    select_factiva_page,
)
from app.config import Settings

logger = logging.getLogger(__name__)

# Factiva Home (the Newsstand) through UT Austin's EZproxy. Overridden by
# FACTIVA_START_URL. Reached only after the UT Libraries entry link signs in.
DEFAULT_START_URL = "https://global-factiva-com.ezproxy.lib.utexas.edu/sb/SimpleSearch.aspx?NAPC=p"

# The Search Builder's controls, read off the live page:
#   #ftx  free-text query box (textarea)
#   #dr   date range     #hso  sort order
SEARCH_QUERY_SELECTORS = ("#ftx", "textarea.searchBuilder", "textarea[name='ftx']")
# Real submit controls only, searched *inside the query box's own form*. The
# "Search" item in the top navigation reloads the empty form (discarding the
# query), and an unrelated submit button elsewhere on the page — a consent or
# feedback widget — must never be clicked instead.
SEARCH_SUBMIT_SELECTORS = (
    "input[type='submit'][value='Search' i]",
    "input[type='button'][value='Search' i]",
    "button[type='submit']",
    "#btnSearch",
    "#btnSearchBottom",
    "#searchButton",
    "[role='button']:has-text('Search')",
)

# The Newsstand's article viewer, read off the live DOM: clicking a headline
# trigger opens the article in a SimpleModal popup on the same page.
ARTICLE_MODAL_SELECTORS = ("#dj_modal-article", "#divArticlePopup", ".simplemodal-data")
ARTICLE_MODAL_CLOSE_SELECTORS = (
    ".simplemodal-close",
    ".modalCloseImg",
    "#divArticlePopup [class*='close']",
)
# Accession numbers are strictly alphanumeric; anything else must never be
# interpolated into a CSS selector.
_ACCESSION_RE = re.compile(r"^[A-Za-z0-9]{10,40}$")


@runtime_checkable
class FactivaPageSource(Protocol):
    """Everything the collector needs from a browser, as HTML strings.

    ``current_url`` is the page's URL after redirects — the collector needs
    it to tell an authenticated Factiva page from an EZproxy/UT login bounce.
    """

    @property
    def current_url(self) -> str: ...

    async def open_start_page(self) -> str: ...

    async def open_url(self, url: str) -> str: ...

    async def select_section(self, publication_key: str, section_label: str) -> str: ...

    async def select_date(self, publication_key: str, date_label: str) -> str: ...

    async def next_newsstand_page(self) -> str | None: ...


class PlaywrightFactivaSource:
    """Drives Factiva in the persistent authenticated profile.

    UNVERIFIED against the live site: selector strategies are deliberately
    tolerant and every step reports what it actually found so the first
    authenticated dry run can confirm or correct them.
    """

    def __init__(self, settings: Settings, headless: bool | None = None) -> None:
        self.settings = settings
        self.start_url = settings.factiva_start_url or DEFAULT_START_URL
        self.headless = settings.headless_after_initial_auth if headless is None else headless
        self.timeout_ms = int(settings.factiva_timeout_seconds * 1000)
        self.page_delay = settings.factiva_page_delay_seconds
        self._playwright: Any = None
        self._context: Any = None
        self._page: Any = None
        self._last_action = 0.0
        self._current_url = ""
        self.restored_cookies = 0
        # Non-fatal problems from the last search (e.g. a date range that did
        # not apply), surfaced in the run report.
        self.search_notes: list[str] = []
        # Whether the last search page carried a bot-detection widget. Noted
        # only; it is never interacted with.
        self.captcha_present = False
        # The page holding the currently open article modal, and whether a
        # View All page had to be opened to reach it.
        self._article_page: Any = None
        self._article_via_view_all = False
        # Stored-credential SSO submissions made this run (bounded by
        # settings.factiva_max_sso_submissions).
        self._sso_submissions = 0
        # One re-entry through the UT Libraries database page per run.
        self._entry_reentry_attempted = False
        # Set once a page actually shows Factiva: gates the session save.
        self._reached_factiva = False
        # What auto-recovery actually tried, in order. Every step used to be a
        # silent `return False`, so a morning that failed to sign back in left
        # no record of WHY — no stored credentials? no form? Duo? — and the
        # 2026-08-12 lapse could not be told apart from any other (2026-08-12).
        self.recovery_trace: list[str] = []

    @property
    def current_url(self) -> str:
        return self._current_url

    async def __aenter__(self) -> PlaywrightFactivaSource:
        from playwright.async_api import async_playwright

        profile_dir = self.settings.resolve(self.settings.browser_profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = await async_playwright().start()
        self._context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(profile_dir),
            headless=self.headless,
            viewport={"width": 1440, "height": 960},
        )
        # Restore the SSO/EZproxy session cookies captured during auth-init.
        # Chromium drops session cookies on close, so the persistent profile
        # alone is not enough to stay signed in between processes.
        from app.auth.session_state import seed_context

        self.restored_cookies = await seed_context(self._context, self.settings)

        self._page = (
            self._context.pages[0] if self._context.pages else await self._context.new_page()
        )
        self._page.set_default_timeout(self.timeout_ms)
        return self

    async def __aexit__(self, *exc: object) -> None:
        # Persist the session BEFORE closing: Chromium drops session cookies
        # on close, and UT/EZproxy issue exactly those. Without this, every
        # run restored a snapshot that only `auth-init` ever refreshed, so
        # the stored login aged from the last MANUAL sign-in no matter how
        # many successful runs happened in between — and once it aged out,
        # the 7 a.m. run met a Duo prompt with nobody there (2026-08-05).
        await self._persist_session()
        if self._context is not None:
            with contextlib.suppress(Exception):
                await self._context.close()
        if self._playwright is not None:
            with contextlib.suppress(Exception):
                await self._playwright.stop()
        self._context = None
        self._playwright = None
        self._page = None

    async def _persist_session(self) -> bool:
        """Save the refreshed login cookies when this run reached Factiva.

        Only after a confirmed authenticated view: writing a snapshot from a
        run that never got in would overwrite good cookies with a logged-out
        state. Never raises — a failed save must not fail the run.
        """
        if self._context is None or not self._reached_factiva:
            return False
        from app.auth.session_state import save_state

        try:
            saved = await save_state(self._context, self.settings)
        except Exception as exc:
            logger.warning("factiva: could not persist the session (%s)", type(exc).__name__)
            return False
        if saved is not None:
            logger.info("factiva: refreshed login session saved for the next run")
        return saved is not None

    async def _pace(self) -> None:
        elapsed = time.monotonic() - self._last_action
        if elapsed < self.page_delay:
            await asyncio.sleep(self.page_delay - elapsed)
        self._last_action = time.monotonic()

    async def _settle(self) -> str:
        """Wait for the page to stop moving, then read its HTML.

        ``page.content()`` raises while a navigation is in flight (clicking a
        JS control starts one), so this retries instead of failing the run.
        Returns "" if the page never settles — callers must treat that as
        "no content", never as "parse whatever is on screen".
        """
        for attempt in range(3):
            with contextlib.suppress(Exception):
                await self._page.wait_for_load_state("domcontentloaded", timeout=8_000)
            with contextlib.suppress(Exception):
                await self._page.wait_for_load_state("networkidle", timeout=8_000)
            with contextlib.suppress(Exception):
                self._current_url = str(self._page.url)
            try:
                return str(await self._page.content())
            except Exception:
                if attempt == 2:
                    logger.info("page did not settle; returning no content")
                    return ""
                await asyncio.sleep(1.5)
        return ""

    async def page_observations(self) -> list[PageObservation]:
        """Every open page in the context, as (url, html) observations.

        Factiva may arrive in a new tab or a popup, so the page we navigated
        is not necessarily the page showing Factiva.
        """
        observations: list[PageObservation] = []
        if self._context is None:
            return observations
        for index, page in enumerate(list(self._context.pages)):
            url, html = "", ""
            with contextlib.suppress(Exception):
                url = str(page.url)
            with contextlib.suppress(Exception):
                html = str(await page.content())
            observations.append(PageObservation(url=url, html=html, index=index))
        return observations

    async def _wait_for_factiva(self, settle_seconds: float = 20.0) -> None:
        """Give redirects and the client-rendered app time to finish.

        Polls every open page until one shows Factiva, so a redirect landing
        in another tab is picked up too. A SAML handshake still in flight
        (auto-submitting Shibboleth form) extends the wait rather than being
        mistaken for a final answer. An expired session that lands on the UT
        SSO password form gets one sign-in attempt from the OS keyring; any
        OTHER sign-in wall — EZproxy's 404 dead end, or Dow Jones' own
        Factiva login page — is recovered by re-entering through the
        library link, which is what a person does and what actually works.
        """
        from app.collectors.factiva_parser import is_duosecurity_url, is_ut_login_url

        deadline = time.monotonic() + settle_seconds
        saml_grace_used = False
        second_factor_grace_used = False
        while time.monotonic() < deadline:
            observations = await self.page_observations()
            if select_factiva_page(observations) is not None:
                if self.recovery_trace:
                    self.recovery_trace.append("factiva-reached")
                    logger.info(
                        "factiva: auto-recovery reached Factiva; steps: %s",
                        " -> ".join(self.recovery_trace),
                    )
                return
            if not saml_grace_used and any(is_saml_in_flight(o.html) for o in observations):
                saml_grace_used = True
                deadline = max(deadline, time.monotonic() + settle_seconds)
                logger.info("SAML handshake in progress; waiting for it to complete")
            if any(is_duosecurity_url(o.url) for o in observations):
                # Duo, mid-verification. A trusted device completes this with
                # no interaction, so the only correct behaviour is to WAIT --
                # never to treat it as a dead sign-in wall and give up. Duo is
                # still never automated or clicked; an interactive challenge
                # simply runs out the clock and stops the source as before.
                # ONE extension, granted on first sight. Re-extending on every
                # poll held an unapproved prompt open forever (live
                # 2026-09-28), so the source never stopped and the user was
                # never told Duo needed them.
                if not second_factor_grace_used:
                    second_factor_grace_used = True
                    if "duo-in-progress" not in self.recovery_trace:
                        self.recovery_trace.append("duo-in-progress")
                    logger.info("factiva: Duo verification in progress; waiting for it")
                    deadline = max(
                        deadline,
                        time.monotonic() + self.settings.factiva_signin_settle_seconds,
                    )
            elif any(is_ut_login_url(o.url) for o in observations):
                # THE ENTRY LINK FIRST. The UT Libraries link is the one that
                # establishes an entitled session; the proxied start URL only
                # works while its cookies are still good. Filling whatever form
                # the bounced start URL happened to show spent the credential
                # budget on the wrong chain, so the form that appears AFTER
                # re-entry -- the one that actually leads to Factiva -- was
                # never filled, and every lapse ended AUTH_REQUIRED with the
                # trace `ut-sso-credentials-submitted -> entry-url-opened`
                # (2026-08-23, 2026-08-24).
                recovered = await self._reenter_via_entry_url()
                if not recovered:
                    recovered = await self._attempt_ut_sso_login()
                if recovered:
                    # Give the post-login redirect chain its own full window —
                    # a sign-in chain is slower than a render, and borrowing the
                    # render budget for it made recovery a race against itself.
                    deadline = max(
                        deadline,
                        time.monotonic() + self.settings.factiva_signin_settle_seconds,
                    )
            await asyncio.sleep(1.0)
        if not self._reached_factiva and self.recovery_trace:
            # Say what recovery did and where it stopped. Silence here is what
            # made the 2026-08-12 lapse undiagnosable after the fact.
            logger.warning(
                "factiva: auto-recovery did not reach Factiva; steps: %s",
                " -> ".join(self.recovery_trace),
            )

    async def _attempt_ut_sso_login(self) -> bool:
        """Fill the UT SSO password form from the OS keyring — once per run.

        The one permitted interaction with a login page (policy amended
        2026-07-28 at the user's direction): the user's own credentials, read
        from the OS vault at this moment only, into the IdP's form. Nothing
        is echoed or logged. Duo is never touched — if an interactive Duo
        challenge follows (trusted-device window expired), the surrounding
        wait times out and the source stops with AUTH_REQUIRED exactly as
        before.
        """
        from app.auth.credentials import load_ut_credentials
        from app.collectors.factiva_parser import is_ut_sso_form_url

        if self._context is None:
            return False
        if self._sso_submissions >= self.settings.factiva_max_sso_submissions:
            if "sso-submission-budget-spent" not in self.recovery_trace:
                self.recovery_trace.append("sso-submission-budget-spent")
            return False
        credentials = load_ut_credentials()
        if credentials is None:
            # The single thing unattended recovery cannot proceed without, and
            # for a long time the quietest failure in the system.
            if "no-stored-credentials" not in self.recovery_trace:
                self.recovery_trace.append("no-stored-credentials")
                logger.warning(
                    "factiva: no UT credentials in the OS keyring — unattended "
                    "sign-in is impossible. Run: python -m app.cli auth-store"
                )
            return False
        page = None
        for candidate in list(self._context.pages):
            with contextlib.suppress(Exception):
                # UT's identity provider ONLY — never EZproxy's own login and
                # never a publisher's form (Dow Jones serves a sign-in page
                # through the proxy; UT credentials must never reach it).
                if is_ut_sso_form_url(str(candidate.url)):
                    page = candidate
                    break
        if page is None:
            if "no-ut-sso-form-open" not in self.recovery_trace:
                self.recovery_trace.append("no-ut-sso-form-open")
            return False
        if "ut-sso-form-detected" not in self.recovery_trace:
            self.recovery_trace.append("ut-sso-form-detected")
        eid, password = credentials
        try:
            user_box = None
            for selector in (
                "#username",
                "input[name='j_username']",
                "input[name='username']",
                "input[name='eid']",
                "input[type='email']",
                "input[type='text']",
            ):
                with contextlib.suppress(Exception):
                    user_box = await page.query_selector(selector)
                    if user_box is not None:
                        break
            pass_box = await page.query_selector("input[type='password']")
            if user_box is None or pass_box is None:
                # No form means no credential was submitted, so this must not
                # consume the one-attempt budget — that budget exists to avoid
                # repeated submissions (lockout), not to limit page loads.
                # Burning it here left the real form unfilled after re-entry.
                logger.info("factiva: UT sign-in page found but its form was not recognized")
                self.recovery_trace.append("sso-form-not-recognized")
                return False
            self._sso_submissions += 1
            self.recovery_trace.append("ut-sso-credentials-submitted")
            await user_box.fill(eid)
            await pass_box.fill(password)
            for selector in (
                "button[name='_eventId_proceed']",
                "input[name='_eventId_proceed']",
                "button[type='submit']",
                "input[type='submit']",
            ):
                with contextlib.suppress(Exception):
                    element = await page.query_selector(selector)
                    if element is not None:
                        await element.click()
                        logger.info("factiva: signed in to UT SSO with stored credentials")
                        return True
            with contextlib.suppress(Exception):
                await pass_box.press("Enter")
                logger.info("factiva: signed in to UT SSO with stored credentials")
                return True
        except Exception as exc:
            logger.warning("factiva: UT SSO sign-in attempt failed (%s)", type(exc).__name__)
        return False

    async def _reenter_via_entry_url(self) -> bool:
        """Start a fresh proxy session through the UT Libraries entry page.

        When the EZproxy session dies, EZproxy may bounce the proxied request
        to its own sign-in host while KEEPING the requested path
        (login.ezproxy…/Pages/Index), which simply 404s — there is no form to
        sign in with, so the session can never recover on that page. This took
        all four Factiva papers out of the 2026-08-04 brief.

        The ordinary way back is the route a person takes: open the library's
        database page and click its Factiva link, exactly as ``auth-init``
        does. Nothing is bypassed; the SSO form that follows still gets the
        single stored-credential fill, and Duo is never automated.
        """
        from app.auth.factiva_login import click_factiva_access_link
        from app.collectors.factiva_parser import is_ut_library_url

        if self._entry_reentry_attempted or self._page is None:
            return False
        entry_url = self.settings.factiva_entry_url
        if not entry_url:
            return False
        self._entry_reentry_attempted = True
        try:
            await self._page.goto(entry_url, wait_until="domcontentloaded", timeout=60_000)
            clicked = await click_factiva_access_link(self._page, entry_url)
            landed = str(self._page.url)
        except Exception as exc:
            logger.warning(
                "factiva: re-entry through the UT Libraries page failed (%s)",
                type(exc).__name__,
            )
            self.recovery_trace.append(f"entry-url-navigation-failed:{type(exc).__name__}")
            return False
        self.recovery_trace.append("entry-url-opened")
        if clicked:
            logger.info(
                "factiva: proxy sign-in dead-ended; re-entered through the "
                "UT Libraries database page"
            )
            return True
        # Finding no link is NOT a failure. Probed live 2026-08-10:
        # guides.lib.utexas.edu/db/144 no longer renders a page with a Factiva
        # link — it redirects straight into EZproxy → Factiva → UT SSO. The
        # navigation IS the access link. Reporting False here cost the caller
        # its settle-window extension, so the SSO form this very redirect
        # lands on never got the time to be filled on a later poll.
        if not is_ut_library_url(landed):
            logger.info(
                "factiva: re-entered through the UT Libraries entry URL "
                "(it redirected into the proxy sign-in chain by itself)"
            )
            return True
        logger.warning(
            "factiva: the UT Libraries entry page neither redirected nor "
            "offered a Factiva access link"
        )
        return False

    async def frame_snapshots(self) -> list[tuple[str, str]]:
        """(url, html) for the current page and each of its frames.

        Factiva may render the Newsstand inside an iframe, which
        ``page.content()`` does not include.
        """
        snapshots: list[tuple[str, str]] = []
        if self._page is None:
            return snapshots
        with contextlib.suppress(Exception):
            snapshots.append((str(self._page.url), str(await self._page.content())))
        with contextlib.suppress(Exception):
            for frame in self._page.frames:
                if frame is self._page.main_frame:
                    continue
                with contextlib.suppress(Exception):
                    snapshots.append((str(frame.url), str(await frame.content())))
        return snapshots

    async def focus_factiva_page(self) -> SessionVerdict:
        """Select the page actually displaying Factiva and make it current.

        Returns the sanitized session verdict; the caller decides what to do.
        """
        observations = await self.page_observations()
        verdict = classify_session(observations)
        selected = select_factiva_page(observations)
        if selected is not None and self._context is not None:
            self._reached_factiva = True
            with contextlib.suppress(Exception):
                self._page = self._context.pages[selected.index]
                self._page.set_default_timeout(self.timeout_ms)
                self._current_url = selected.url
        logger.info(
            "factiva session: %s across %d page(s); selected %s",
            verdict.status.value,
            len(observations),
            verdict.selected_location or "none",
        )
        return verdict

    async def open_start_page(self) -> str:
        """Sign in through the UT Libraries link, then open the Newsstand.

        The route the user walks (confirmed 2026-09-28): the library link
        redirects by itself through UT SSO (and Duo, when asked) and lands on
        the Factiva Search page; Home from there is the Newsstand. Every
        session takes that route — a saved proxy session makes the redirect
        instant, an expired one gets the stored-credential fill on the form
        the redirect lands on. Duo is waited for, never touched.
        """
        entry_url = self.settings.factiva_entry_url
        html = await self.open_url(entry_url) if entry_url else ""
        # The library link has just been walked: recovery must fill the form
        # it landed on, not reload the library page and start over.
        self._entry_reentry_attempted = bool(entry_url)
        await self._wait_for_factiva(settle_seconds=self.settings.factiva_signin_settle_seconds)
        verdict = await self.focus_factiva_page()
        if verdict.selected_index is None:
            return html
        # Signed in; the redirect lands on Search, which has no publication
        # columns. Home is the page the data is parsed from.
        html = await self.open_url(self.settings.factiva_newsstand_url or self.start_url)
        await self.focus_factiva_page()
        # The Newsstand paints its publication grid after load; give it a
        # moment before the parser looks for controls.
        await self._await_render()
        with contextlib.suppress(Exception):
            return str(await self._page.content())
        return html

    async def _await_render(self, wait_seconds: float | None = None) -> None:
        """Wait for client-rendered content to stabilize (bounded).

        Tracks the TOTAL element count, not anchors: an SPA shell (the /sb/
        search screen starts as a handful of divs) may render content that
        contains no links at all for a while.
        """
        budget = max(
            0.0,
            self.settings.factiva_render_wait_seconds if wait_seconds is None else wait_seconds,
        )
        if budget <= 0 or self._page is None:
            return
        deadline = time.monotonic() + budget
        previous = -1
        stable_ticks = 0
        while time.monotonic() < deadline:
            count = -1
            with contextlib.suppress(Exception):
                count = int(await self._page.evaluate("document.getElementsByTagName('*').length"))
            if count > 0 and count == previous:
                stable_ticks += 1
                # A real page has settled; a near-empty shell (< 30 elements)
                # is likely still loading, so keep waiting for it.
                if count >= 30 or stable_ticks >= 3:
                    return
            else:
                stable_ticks = 0
            previous = count
            await asyncio.sleep(1.0)

    async def open_url(self, url: str) -> str:
        from app.collectors.factiva_parser import is_navigable_href

        await self._pace()
        if not url or not is_navigable_href(url):
            # javascript:/# hrefs are script handlers, not destinations;
            # navigating to them aborts the page load.
            return ""
        if not url.startswith(("http://", "https://")):
            # Factiva's own hrefs are often relative without a leading slash
            # ("archive.newsarticle...."); a raw goto on those crashes.
            from urllib.parse import urljoin

            url = urljoin(self.start_url, url)
        try:
            await self._page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
        except Exception as exc:
            # A navigation that aborts (bad target, timeout, mid-flight
            # renavigation) is "no content", never a crashed publication
            # (live run 20:12 — one raised straight through retrieval).
            logger.info("factiva: navigation failed (%s)", type(exc).__name__)
            return ""
        return await self._settle()

    async def _live_selects(self) -> list[tuple[Any, list[str], bool]]:
        """Every <select> on the live page as (handle, options, is_date).

        A navigation still in flight (e.g. the Newsstand restoring itself
        after a View All) destroys the execution context mid-query. That is a
        moment, not a failure: settle and retry once, and report "no
        controls" rather than crashing the publication.
        """
        from app.collectors.factiva_parser import parse_date_text

        for attempt in range(2):
            try:
                out: list[tuple[Any, list[str], bool]] = []
                for select in await self._page.query_selector_all("select"):
                    options = await select.eval_on_selector_all(
                        "option", "nodes => nodes.map(n => n.textContent.trim())"
                    )
                    parsed = sum(1 for option in options if parse_date_text(option) is not None)
                    is_date = bool(options) and parsed >= max(1, len(options) // 2)
                    out.append((select, list(options), is_date))
                return out
            except Exception as exc:
                if attempt == 0:
                    logger.info(
                        "factiva: page was mid-navigation while reading its controls "
                        "(%s); settling and retrying",
                        type(exc).__name__,
                    )
                    await self._settle()
                    continue
                logger.warning(
                    "factiva: live controls unreadable after retry (%s)", type(exc).__name__
                )
        return []

    async def _find_select(self, publication_key: str, kind: str) -> Any:
        """Locate a publication column's section/date <select>.

        The live columns carry no publication label, so the column is found
        the same way the parser identifies it: by its section vocabulary
        (WSJ "Heard On The Street", NYT "Business/Financial Desk", WaPo
        "A Section"). Returns None rather than guessing — manipulating the
        wrong column's dropdown silently corrupts collection.
        """
        from app.collectors.factiva_config import get_publication

        config = get_publication(publication_key)
        selects = await self._live_selects()

        best = None
        best_score = 0
        for select, options, is_date in selects:
            if is_date:
                continue
            score = config.signature_score(options)
            if score > best_score:
                best, best_score = select, score
        if best is None or best_score < 2:
            logger.info("no live section select matched %s by vocabulary", publication_key)
            return None
        if kind == "section":
            return best

        # The date select lives in the same column: walk up from the matched
        # section select to the container holding both dropdowns.
        column = await best.evaluate_handle(
            "el => { let n = el;"
            " for (let i = 0; i < 6; i++) {"
            "   n = n.parentElement; if (!n) return null;"
            "   if (n.querySelectorAll('select').length >= 2) return n;"
            " } return null; }"
        )
        element = column.as_element() if column else None
        if element is None:
            return None
        from app.collectors.factiva_parser import parse_date_text

        for select in await element.query_selector_all("select"):
            options = await select.eval_on_selector_all(
                "option", "nodes => nodes.map(n => n.textContent.trim())"
            )
            parsed = sum(1 for option in options if parse_date_text(option) is not None)
            if options and parsed >= max(1, len(options) // 2):
                return select
        return None

    async def select_section(self, publication_key: str, section_label: str) -> str:
        """Switch this column's section. Returns "" when the column's control
        could not be found or the choice never took — the caller must then
        skip the section rather than parse an unrelated page.

        Read back, never assume: a silently ignored switch made the NYT file
        its Front Page rows under Business/Financial Desk (run 12:21), and
        dedupe then collapsed the whole paper to five listings.
        """
        await self._pace()
        select = await self._find_select(publication_key, "section")
        if select is None:
            # Perhaps we drifted off the Newsstand (e.g. a previous View All).
            await self.ensure_newsstand()
            select = await self._find_select(publication_key, "section")
        if select is None:
            return ""

        def _norm(text: str) -> str:
            return " ".join((text or "").split())

        before_label = ""
        with contextlib.suppress(Exception):
            before_label = str(
                await select.evaluate("el => (el.selectedOptions[0] || {}).textContent || ''")
            )
        if _norm(before_label) == _norm(section_label):
            # Already on the requested section (e.g. the default Front Page);
            # there is no refresh to wait for.
            return await self._settle()
        before_rows = await self._column_row_marks(select)

        chosen = ""
        for _attempt in range(2):
            with contextlib.suppress(Exception):
                await select.select_option(label=section_label)
            with contextlib.suppress(Exception):
                chosen = str(
                    await select.evaluate("el => (el.selectedOptions[0] || {}).textContent || ''")
                )
            if _norm(chosen) == _norm(section_label):
                break
            await asyncio.sleep(1.0)
        else:
            logger.info(
                "factiva: %s section switch to %r did not take", publication_key, section_label
            )
            return ""

        # The dropdown updates instantly but the row list refreshes lazily —
        # every paper's second section failed this way in one run (13:09,
        # 13:14, 13:18): the control read back correctly while the rows were
        # still the previous section's. Wait for the rows themselves to move.
        #
        # The budget was a hardcoded 12s and that was simply too short: the NYT
        # lost 'Foreign Desk' to it repeatedly, and on 2026-08-13 WaPo lost
        # 'A Section' — its whole national and foreign report — the very first
        # time the section became reachable. Like the search-rows wait, this is
        # now a configurable budget that ENDS the instant the rows move and
        # logs how long they took, so the number stays a measurement rather
        # than a guess.
        budget = max(1.0, self.settings.factiva_section_switch_wait_seconds)
        started = time.monotonic()
        deadline = started + budget
        while time.monotonic() < deadline:
            current = await self._column_row_marks(select)
            if current and current != before_rows:
                logger.info(
                    "factiva: %s rows refreshed for %r after %.1fs",
                    publication_key,
                    section_label,
                    time.monotonic() - started,
                )
                return await self._settle()
            await asyncio.sleep(1.0)
        logger.info(
            "factiva: %s rows did not refresh after switching to %r within %.0fs",
            publication_key,
            section_label,
            budget,
        )
        return ""  # caller skips the section; the overlap guard is the backstop

    async def _column_row_marks(self, select: Any) -> list[str]:
        """Identity marks of the rows in this select's own column."""
        with contextlib.suppress(Exception):
            marks = await select.evaluate(
                "el => { let n = el;"
                " for (let i = 0; i < 6; i++) {"
                "   n = n.parentElement; if (!n) return [];"
                "   const a = [...n.querySelectorAll('a.article-view-trigger')];"
                "   if (a.length) return a.slice(0, 8)"
                "     .map(x => (x.getAttribute('href') || '') + '|' + (x.id || ''));"
                " } return []; }"
            )
            return [str(m) for m in marks]
        return []

    async def ensure_newsstand(self) -> str:
        """Make sure the browser is back on the Newsstand, reloading if needed.

        The Newsstand paints its columns client-side after load, so a reload
        must also wait for the repaint: reading the page a moment too early
        cost the NYT its entire collection (live run 19:01 — its dropdowns
        were looked for on a not-yet-painted page while WaPo, seconds later,
        found the same page fine).
        """
        from app.collectors.factiva_parser import has_newsstand_columns

        html = ""
        with contextlib.suppress(Exception):
            html = str(await self._page.content())
        if html and has_newsstand_columns(html):
            return html
        logger.info("restoring the Newsstand page")
        html = await self.open_url(self.settings.factiva_start_url or self.start_url)
        await self._await_render()
        with contextlib.suppress(Exception):
            html = str(await self._page.content())
        return html

    async def select_date(self, publication_key: str, date_label: str) -> str:
        await self._pace()
        select = await self._find_select(publication_key, "date")
        if select is None:
            return await self._settle()
        with contextlib.suppress(Exception):
            await select.select_option(label=date_label)
        return await self._settle()

    async def open_view_all(self, publication_key: str) -> str | None:
        """Click the column's JS "View All" control and return the resulting
        page's HTML (new tab or same-page navigation). None when unavailable.

        This is exactly what a signed-in user clicks; nothing is bypassed.
        """
        await self._pace()
        section = await self._find_select(publication_key, "section")
        if section is None:
            logger.info("factiva: no section control found for %s; no View All", publication_key)
            return None
        link = await section.evaluate_handle(
            "el => { let n = el;"
            " for (let i = 0; i < 6; i++) {"
            "   n = n.parentElement; if (!n) return null;"
            # A column holds its own two controls (section + date). More than
            # that means we have climbed out of this publication's column, and
            # the next "View All" would belong to some other list entirely.
            "   if (n.querySelectorAll('select').length > 2) return null;"
            "   const a = [...n.querySelectorAll('a')]"
            "     .find(x => /view all/i.test(x.textContent || ''));"
            "   if (a) return a;"
            " } return null; }"
        )
        element = link.as_element() if link else None
        if element is None:
            logger.info("factiva: no View All control near the %s column", publication_key)
            return None
        pages_before = len(self._context.pages)
        url_before = str(self._page.url)
        try:
            # View All navigates this tab to the /ha/ results page. A plain
            # click() waits on that navigation and timed out after 90s (live
            # 2026-09-28) while the rows were already up in ~10s, so every
            # section kept only its column's five rows. Dispatch the click;
            # wait for the rows instead.
            await element.click(no_wait_after=True)
        except Exception as exc:
            # The first line of a Playwright error names the actionability
            # check that failed (not visible / intercepted / not stable) —
            # the type alone ("TimeoutError") left three live runs guessing.
            reason = (str(exc).strip().splitlines() or [""])[0][:200]
            logger.info(
                "factiva: View All click failed for %s (%s: %s)",
                publication_key,
                type(exc).__name__,
                reason,
            )
            return None
        await asyncio.sleep(1.0)
        if len(self._context.pages) > pages_before:
            # Opened in a new tab: read it there.
            self._view_all_page = self._context.pages[-1]
            with contextlib.suppress(Exception):
                self._view_all_page.set_default_timeout(self.timeout_ms)
                await self._view_all_page.wait_for_load_state("networkidle", timeout=8_000)
            with contextlib.suppress(Exception):
                self._current_url = str(self._view_all_page.url)
                return str(await self._view_all_page.content())
            return None
        self._view_all_page = None
        # The click returns before the navigation starts. Counting rows now
        # reads the Newsstand itself -- every paper's rows -- as this
        # column's View All (live 2026-09-28: "31 rows after 0s", 26 of them
        # another paper's). Wait for the results page first.
        if not await self._left_page(url_before, self.settings.factiva_section_switch_wait_seconds):
            logger.info("factiva: View All for %s did not open a results page", publication_key)
            return None
        await self._await_search_rows(self.settings.factiva_section_switch_wait_seconds)
        return await self._settle()

    async def _left_page(self, url_before: str, budget_seconds: float) -> bool:
        """Poll until this tab's URL differs from ``url_before`` (bounded)."""
        deadline = time.monotonic() + max(0.0, budget_seconds)
        while True:
            with contextlib.suppress(Exception):
                if str(self._page.url) != url_before:
                    return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(0.25)

    # --- Article viewer (Newsstand popup) ---------------------------------

    async def open_article(
        self, document_id: str, publication_key: str = "", section: str = ""
    ) -> str:
        """Open one article the way a reader does: click its headline trigger.

        Newsstand headlines cannot be navigated to (``href="#"`` or the
        pseudo-target ``archive.newsarticle.<accession>``), so the row is
        located by its accession number and clicked; the article opens in a
        popup on the same page. The row is looked for on the current page,
        then on the Newsstand with the listing's own section selected, then on
        that column's View All page. Returns the page HTML with the popup
        open, or "" when the row or the popup never appeared.

        This clicks exactly what a signed-in user clicks; nothing is bypassed.
        """
        await self._pace()
        if self._page is None or not _ACCESSION_RE.match(document_id or ""):
            return ""
        self._article_page = None
        self._article_via_view_all = False

        target = self._page
        element = await self._find_article_trigger(target, document_id)
        if element is None:
            # The row may belong to another section's list.
            await self.ensure_newsstand()
            if publication_key and section:
                await self.select_section(publication_key, section)
            element = await self._find_article_trigger(target, document_id)
        view_all_state = "not tried"
        if element is None and publication_key:
            # A column shows only a handful of rows; the rest live behind
            # View All, where the same trigger markup is clickable. The
            # results render client-side, so poll briefly rather than reading
            # the list a moment too early.
            html = await self.open_view_all(publication_key)
            if html:
                self._article_via_view_all = True
                target = getattr(self, "_view_all_page", None) or self._page
                view_all_state = "opened"
                deadline = time.monotonic() + 6.0
                while element is None and time.monotonic() < deadline:
                    element = await self._find_article_trigger(target, document_id)
                    if element is None:
                        await asyncio.sleep(1.0)
            else:
                view_all_state = "did not open"
        if element is None:
            logger.info(
                "factiva: no headline trigger found for document %s "
                "(View All %s; the page holds %d trigger(s))",
                document_id,
                view_all_state,
                await self._trigger_count(target),
            )
            return ""

        pages_before = len(self._context.pages) if self._context else 0
        try:
            await element.click()
        except Exception as exc:
            # The handle may have gone stale between finding and clicking
            # (the Newsstand refreshes itself); one re-find is legitimate.
            logger.info(
                "factiva: article click failed for %s (%s); refinding once",
                document_id,
                type(exc).__name__,
            )
            element = await self._find_article_trigger(target, document_id)
            if element is None:
                return ""
            try:
                await element.click()
            except Exception as exc2:
                logger.info(
                    "factiva: article click failed for %s (%s)", document_id, type(exc2).__name__
                )
                return ""
        self._article_page = target

        # Some rows open the article in a new tab rather than the popup
        # (live run 19:01: clicks that produced "popup container none").
        await asyncio.sleep(1.0)
        if self._context and len(self._context.pages) > pages_before:
            tab = self._context.pages[-1]
            self._article_page = tab
            with contextlib.suppress(Exception):
                tab.set_default_timeout(self.timeout_ms)
                await tab.wait_for_load_state("domcontentloaded", timeout=8_000)
            with contextlib.suppress(Exception):
                await tab.wait_for_load_state("networkidle", timeout=8_000)
            html = await self._read_article_page(tab)
            if not html:
                logger.info(
                    "factiva: article tab opened for %s but held no article text", document_id
                )
            return html

        html = await self._await_article_modal(target)
        if not html:
            logger.info("factiva: article popup did not open for document %s", document_id)
        return html

    async def _read_article_page(self, page: Any) -> str:
        """A full article page's HTML, following frames when needed.

        Classic Factiva article views (``/du/article.aspx``) can be
        framesets: the top document holds no text at all and the article
        lives in a child frame (live run 19:01 — navigations that parsed to
        0 words). Prefer the frame with the most text when the top document
        is empty. Shape only is logged, never prose.
        """
        html = ""
        with contextlib.suppress(Exception):
            html = str(await page.content())
        text_length = 0
        with contextlib.suppress(Exception):
            text_length = int(
                await page.evaluate("() => (document.body ? document.body.textContent : '').length")
            )
        if text_length >= 400 or not html:
            return html
        best_html, best_length = html, text_length
        frame_count = 0
        with contextlib.suppress(Exception):
            for frame in page.frames:
                if frame is page.main_frame:
                    continue
                frame_count += 1
                with contextlib.suppress(Exception):
                    frame_html = str(await frame.content())
                    frame_length = int(
                        await frame.evaluate(
                            "() => (document.body ? document.body.textContent : '').length"
                        )
                    )
                    if frame_length > best_length:
                        best_html, best_length = frame_html, frame_length
        logger.info(
            "factiva: article page body held %d chars; best of %d frame(s) held %d",
            text_length,
            frame_count,
            best_length,
        )
        return best_html

    async def _trigger_count(self, page: Any) -> int:
        """How many headline triggers the page holds (diagnostic only).

        Distinguishes "the row is not on this page" (some triggers, ours
        missing) from "the list never rendered" (zero triggers).
        """
        with contextlib.suppress(Exception):
            return len(await page.query_selector_all("a.article-view-trigger"))
        return -1

    async def _find_article_trigger(self, page: Any, document_id: str) -> Any:
        """The clickable headline anchor carrying this accession number.

        A row holds several anchors carrying the accession number (the
        headline trigger, but also a tooltip link with a real href — the DOM
        probe showed both). Clicking the wrong one does nothing, so the
        actual trigger is preferred: by its own attributes first, then the
        trigger *inside the row* that any id-carrying anchor belongs to, and
        a bare id-carrying anchor only as the last resort.
        """
        for selector in (
            f"a.article-view-trigger[href*='{document_id}']",
            f"a.article-view-trigger[id*='{document_id}']",
            f"li:has(a[href*='{document_id}']) a.article-view-trigger",
            f"li:has(a[id*='{document_id}']) a.article-view-trigger",
            f"a[href*='{document_id}']",
            f"a[id*='{document_id}']",
        ):
            with contextlib.suppress(Exception):
                element = await page.query_selector(selector)
                if element is not None:
                    return element
        return None

    async def _await_article_modal(self, page: Any, budget_seconds: float = 20.0) -> str:
        """Wait for the article popup to open *and finish filling*, bounded.

        Reading it a moment too early returns a loading shell that parses as
        0 words, so the popup's text length must hold still across two polls
        before the page is handed back.
        """
        deadline = time.monotonic() + budget_seconds
        previous = -1
        matched = "none"
        while time.monotonic() < deadline:
            length = 0
            for selector in ARTICLE_MODAL_SELECTORS:
                with contextlib.suppress(Exception):
                    element = await page.query_selector(selector)
                    if element is not None:
                        matched = selector
                        length = int(await element.evaluate("el => (el.textContent || '').length"))
                        break
            if length >= 400 and length == previous:
                with contextlib.suppress(Exception):
                    self._current_url = str(page.url)
                with contextlib.suppress(Exception):
                    return str(await page.content())
                return ""
            previous = length
            await asyncio.sleep(0.5)
        # Say why: "none" = no popup container at all (the click did nothing
        # or the viewer uses other markup); a selector with a small length =
        # the popup opened but never filled within the budget.
        logger.info(
            "factiva: popup container %s held %d chars after %.0fs",
            matched,
            max(previous, 0),
            budget_seconds,
        )
        return ""

    async def _article_modal_open(self, page: Any) -> bool:
        for selector in ARTICLE_MODAL_SELECTORS:
            with contextlib.suppress(Exception):
                element = await page.query_selector(selector)
                if element is not None and await element.is_visible():
                    return True
        return False

    async def close_article(self) -> None:
        """Dismiss the article view so the next row can be clicked.

        Verified, not assumed: a popup left open would sit on top of every
        later click. An article that opened in its own tab is simply closed;
        for the popup, Escape first (the modal's own close), then the close
        control, then restoring the Newsstand as the last resort.
        """
        page = self._article_page or self._page
        via_view_all = self._article_via_view_all
        self._article_page = None
        self._article_via_view_all = False
        if page is None:
            return
        if page is not self._page and page is not getattr(self, "_view_all_page", None):
            # The article opened in its own tab: closing it is the whole job.
            with contextlib.suppress(Exception):
                await page.close()
            if via_view_all:
                await self.close_view_all()
            return
        with contextlib.suppress(Exception):
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.5)
        if await self._article_modal_open(page):
            for selector in ARTICLE_MODAL_CLOSE_SELECTORS:
                with contextlib.suppress(Exception):
                    element = await page.query_selector(selector)
                    if element is not None:
                        await element.click()
                        await asyncio.sleep(0.5)
                        break
        still_open = await self._article_modal_open(page)
        if via_view_all:
            # Also restores the Newsstand, so a stuck popup on the View All
            # page cannot leak into the next publication's collection.
            await self.close_view_all()
        elif still_open:
            logger.info("factiva: article popup did not close; restoring the Newsstand")
            await self.ensure_newsstand()

    # --- Search Builder (Financial Times) ---------------------------------

    async def open_search_page(self) -> str:
        """Open the Search Builder, falling back to the top-nav route."""
        html = await self.open_url(self.settings.factiva_search_url)
        await self._await_render()
        with contextlib.suppress(Exception):
            html = str(await self._page.content())
        if await self._query_box() is None and await self.click_nav_text("Search"):
            await self._await_render()
            with contextlib.suppress(Exception):
                html = str(await self._page.content())
        return html

    async def _query_box(self) -> Any:
        if self._page is None:
            return None
        for selector in SEARCH_QUERY_SELECTORS:
            with contextlib.suppress(Exception):
                element = await self._page.query_selector(selector)
                if element is not None:
                    return element
        return None

    async def _choose_option(self, selector: str, label: str) -> bool:
        """Set a dropdown, reporting whether the choice actually took.

        A silently ignored date range would widen the search without anyone
        noticing, so the selection is read back rather than assumed. The same
        control is spelled differently in different places ("Most recent
        first" on the form, "Sort by: Most recent first" on the results page,
        where the id also appears twice), so every candidate is tried.
        """
        if not label or self._page is None:
            return False
        wanted = " ".join(label.split())
        candidates = [wanted, f"Sort by: {wanted}"]
        for element in await self._page.query_selector_all(selector):
            for candidate in candidates:
                with contextlib.suppress(Exception):
                    await element.select_option(label=candidate)
                    chosen = await element.evaluate(
                        "el => (el.selectedOptions[0] || {}).textContent || ''"
                    )
                    if " ".join(str(chosen).split()) == candidate:
                        return True
        return False

    async def _captcha_frames(self) -> list[str]:
        """Bot-detection frames on the current page, if any.

        Reported, never touched: this app does not solve, click, or evade
        challenges. See ``factiva_parser.captcha_frames``.
        """
        from app.collectors.factiva_parser import captcha_frames

        if self._page is None:
            return []
        with contextlib.suppress(Exception):
            return captcha_frames([str(frame.url) for frame in self._page.frames])
        return []

    async def _search_form(self) -> Any:
        """The form containing the free-text box, when there is one."""
        box = await self._query_box()
        if box is None:
            return None
        with contextlib.suppress(Exception):
            handle = await box.evaluate_handle("el => el.closest('form')")
            return handle.as_element() if handle else None
        return None

    async def _submit_search(self) -> bool:
        """Click the query box's own form's Search control.

        Scoped to that form: clicking a submit button belonging to some other
        widget would navigate away with the query unsent. When no control
        matches, the page's clickable controls are logged (identity and
        caption only) so the next run shows which one to use.
        """
        form = await self._search_form()
        root = form if form is not None else self._page
        for selector in SEARCH_SUBMIT_SELECTORS:
            with contextlib.suppress(Exception):
                element = await root.query_selector(selector)
                if element is not None:
                    await element.click()
                    return True
        logger.warning(
            "factiva search: no submit control matched inside the search form; page offers %s",
            "; ".join(await self._describe_clickables()) or "nothing clickable",
        )
        return False

    async def _describe_clickables(self) -> list[str]:
        """Buttons and links as tag/id/type plus their visible label.

        Labels of buttons only — never the contents of a text field.
        """
        if self._page is None:
            return []
        with contextlib.suppress(Exception):
            described = await self._page.evaluate(
                "() => [...document.querySelectorAll("
                "  \"input[type='submit'],input[type='button'],input[type='image'],\""
                "  + \"button,a[onclick],[role='button']\")]"
                "  .slice(0, 25)"
                "  .map(n => `${n.tagName.toLowerCase()}#${n.id || '-'}`"
                "    + `[${n.type || '-'}] `"
                "    + JSON.stringify(((n.value || n.title || n.textContent) || '')"
                "        .trim().slice(0, 30)))"
            )
            return [str(item) for item in described]
        return []

    async def _await_search_rows(self, budget_seconds: float | None = None) -> int:
        """Wait for the results page to carry result rows, not just markup.

        ``_await_render`` watches the total element count, which the search
        screen's own shell satisfies long before a single row arrives — so a
        slow results page reads as an empty one (2026-08-07: the FT lost for
        the day against a search that held 60 rows minutes later). Rows are
        counted with the collector's own parser, so "ready" here means what
        the collector will actually be able to read.

        Returns the row count, which is 0 when the budget runs out — the
        caller reports that, and never mistakes it for "no news today".
        """
        from app.collectors.factiva_parser import extract_listings

        budget = (
            self.settings.factiva_search_rows_wait_seconds
            if budget_seconds is None
            else budget_seconds
        )
        if budget <= 0 or self._page is None:
            return 0
        started = time.monotonic()
        deadline = started + budget
        while True:
            html = ""
            with contextlib.suppress(Exception):
                html = str(await self._page.content())
            if html:
                rows = len(extract_listings(html, base_url=self.settings.factiva_search_url))
                if rows:
                    # Logged so the budget below stays a measurement rather
                    # than a guess: this page is routinely slow.
                    logger.info(
                        "factiva search: %d row(s) rendered after %.0fs",
                        rows,
                        time.monotonic() - started,
                    )
                    return rows
            if time.monotonic() >= deadline:
                logger.warning(
                    "factiva search: no result rows after %.0fs; reporting an empty page",
                    budget,
                )
                return 0
            await asyncio.sleep(1.0)

    async def run_search(self, query: str, date_range: str = "", sort: str = "") -> str:
        """Run a source-restricted search and return the results page HTML.

        Returns "" when the form could not be operated or the submission did
        not visibly go anywhere — the caller must then report the failure,
        never parse whatever page is on screen.
        """
        await self._pace()
        self.search_notes = []
        await self.open_search_page()
        box = await self._query_box()
        if box is None:
            logger.warning("factiva search: free-text query box not found on the search page")
            return ""
        try:
            await box.fill(query)
        except Exception:
            logger.warning("factiva search: query box could not be filled")
            return ""
        if date_range and not await self._choose_option("#dr", date_range):
            # The search still runs, but over a wider window than intended.
            self.search_notes.append(f"date range '{date_range}' could not be applied")
            logger.warning("factiva search: date range %r could not be applied", date_range)
        if sort and not await self._choose_option("#hso", sort):
            self.search_notes.append(f"sort '{sort}' could not be applied")

        before_url = self._current_url
        if not await self._submit_search():
            return ""
        await self._await_render()
        await self._await_search_rows()
        html = await self._settle()
        self.captcha_present = bool(await self._captcha_frames())
        if self.captcha_present:
            # Never interacted with — only noticed. The collector stops if it
            # turns out to be standing in place of the results.
            logger.info("factiva search: a bot-detection widget is present on the results page")
        if not html:
            return ""
        # Prove the submission went somewhere: an unchanged URL that still
        # shows the query box means the click did nothing, and the empty form
        # must not be handed back as though it were results.
        if self._current_url == before_url and await self._query_box() is not None:
            logger.warning("factiva search: submitting the query did not open a results page")
            return ""
        return html

    async def click_first_article(self) -> bool:
        """Open the first headline the way a reader would — by clicking it.

        Newsstand headlines are script triggers (``href="#"``), so they are
        opened, not navigated to. Used by the probe to capture the shape of
        the article view.
        """
        if self._page is None:
            return False
        pages_before = len(self._context.pages) if self._context else 0
        for selector in ("a.article-view-trigger", "a[class*='eadline']"):
            with contextlib.suppress(Exception):
                element = await self._page.query_selector(selector)
                if element is None:
                    continue
                await element.click()
                await asyncio.sleep(2.0)
                if self._context and len(self._context.pages) > pages_before:
                    self._page = self._context.pages[-1]  # opened in a new tab
                    self._page.set_default_timeout(self.timeout_ms)
                with contextlib.suppress(Exception):
                    self._current_url = str(self._page.url)
                return True
        return False

    async def click_nav_text(self, text: str) -> bool:
        """Click a navigation control by its visible text (probe support).

        Used by --dump-dom --click to reach SPA screens the way a user does.
        Matches visible text only — never generated selectors.
        """
        cleaned = " ".join((text or "").split())
        if not cleaned or self._page is None:
            return False
        for selector in (
            f"a:has-text('{cleaned}')",
            f"button:has-text('{cleaned}')",
            f"[role='menuitem']:has-text('{cleaned}')",
        ):
            with contextlib.suppress(Exception):
                element = await self._page.query_selector(selector)
                if element is not None:
                    await element.click()
                    await self._settle()
                    return True
        return False

    async def close_view_all(self) -> None:
        """Return to the Newsstand after reading a View All page.

        Verified, not assumed: if going back does not land on the Newsstand,
        it is reloaded. Leaving the browser on a results page caused the next
        publication to read this paper's articles as its own.
        """
        page = getattr(self, "_view_all_page", None)
        if page is not None:
            with contextlib.suppress(Exception):
                await page.close()
            self._view_all_page = None
        with contextlib.suppress(Exception):
            self._current_url = str(self._page.url)
        # ensure_newsstand reloads only when the page is not the Newsstand, so
        # this is safe even when no View All was actually opened.
        await self.ensure_newsstand()

    async def next_newsstand_page(self) -> str | None:
        """Advance the Newsstand carousel when a publication is not on page one."""
        await self._pace()
        for selector in (
            "a[rel='next']",
            "a.carousel-next",
            "a:has-text('Next')",
            "button:has-text('Next')",
        ):
            with contextlib.suppress(Exception):
                element = await self._page.query_selector(selector)
                if element is not None:
                    await element.click()
                    return await self._settle()
        return None


# The offline test double lives in tests/fixtures/factiva_source.py so this
# module stays purely the browser driver (untestable without a real browser,
# like app/collectors/browser_fetch.py).
