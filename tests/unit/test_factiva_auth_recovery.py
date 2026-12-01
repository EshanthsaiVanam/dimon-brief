"""Recovery from an expired EZproxy session (regression: 2026-08-04 outage).

That morning the proxy session died, EZproxy bounced the Factiva request to
its own sign-in host while keeping the requested path
(login.ezproxy…/Pages/Index), and that URL 404s — no form, nothing to sign
in with. All four Factiva papers dropped out of the brief. These tests pin
the three behaviors that get the run back on its feet.
"""

from __future__ import annotations

import pytest

from app.collectors.factiva_browser import PlaywrightFactivaSource
from app.config import Settings

ENTRY_URL = "https://guides.lib.utexas.edu/db/144"
DEAD_END_URL = "https://login.ezproxy.lib.utexas.edu/Pages/Index"
SSO_FORM_URL = "https://login.utexas.edu/idp/profile/SAML2/Redirect/SSO"
# Dow Jones' own Factiva sign-in, served through the UT proxy (live 2026-08-05).
PUBLISHER_LOGIN_URL = "https://sso-accounts-dowjones-com.ezproxy.lib.utexas.edu/login-page"


class FakeElement:
    def __init__(self) -> None:
        self.filled: str | None = None
        self.clicked = False
        self.pressed: str | None = None

    async def fill(self, value: str) -> None:
        self.filled = value

    async def click(self) -> None:
        self.clicked = True

    async def press(self, key: str) -> None:
        self.pressed = key

    async def is_visible(self) -> bool:
        return True


class FakePage:
    """Minimal Playwright page: a selector map plus navigation recording."""

    def __init__(self, url: str, selectors: dict[str, FakeElement] | None = None) -> None:
        self.url = url
        self._selectors = selectors or {}
        self.goto_calls: list[str] = []
        self.default_timeout: int | None = None

    async def query_selector(self, selector: str) -> FakeElement | None:
        return self._selectors.get(selector)

    async def goto(self, url: str, **_kwargs: object) -> None:
        self.goto_calls.append(url)
        self.url = url

    async def content(self) -> str:
        return "<html></html>"

    def set_default_timeout(self, ms: int) -> None:
        self.default_timeout = ms


class FakeContext:
    def __init__(self, pages: list[FakePage]) -> None:
        self.pages = pages


def make_source(page: FakePage, signin_settle_seconds: float = 0.05) -> PlaywrightFactivaSource:
    # Production grants a sign-in chain 90s; a test must not sit through it.
    settings = Settings(
        _env_file=None,
        factiva_entry_url=ENTRY_URL,
        factiva_signin_settle_seconds=signin_settle_seconds,
    )
    source = PlaywrightFactivaSource(settings, headless=True)
    source._context = FakeContext([page])  # type: ignore[assignment]
    source._page = page
    return source


def sso_form_page() -> tuple[FakePage, dict[str, FakeElement]]:
    boxes = {
        "#username": FakeElement(),
        "input[type='password']": FakeElement(),
        "button[type='submit']": FakeElement(),
    }
    return FakePage(SSO_FORM_URL, boxes), boxes


@pytest.fixture
def stored_credentials(monkeypatch: pytest.MonkeyPatch) -> tuple[str, str]:
    creds = ("test-eid", "not-a-real-password")  # pragma: allowlist secret
    import app.auth.credentials as credentials_module

    monkeypatch.setattr(credentials_module, "load_ut_credentials", lambda: creds)
    return creds


class TestSsoAttemptBudget:
    async def test_formless_page_does_not_consume_the_one_attempt(self, stored_credentials):
        """The dead-end 404 has no form, so nothing is submitted — and the
        single sign-in attempt must survive for the real form that follows
        re-entry. Consuming it here left the recovered form unfilled."""
        source = make_source(FakePage(DEAD_END_URL))
        assert await source._attempt_ut_sso_login() is False
        assert source._sso_submissions == 0

    async def test_real_form_is_filled_and_consumes_the_attempt(self, stored_credentials):
        page, boxes = sso_form_page()
        source = make_source(page)
        eid, password = stored_credentials

        assert await source._attempt_ut_sso_login() is True
        assert boxes["#username"].filled == eid
        assert boxes["input[type='password']"].filled == password
        assert boxes["button[type='submit']"].clicked is True
        assert source._sso_submissions == 1

        # The budget is per-chain now, not one-per-run: the start URL bounce
        # and the post-re-entry form are two legitimate submissions. It is
        # still bounded, so repeated submission (lockout) stays impossible.
        assert source.settings.factiva_max_sso_submissions == 2
        assert await source._attempt_ut_sso_login() is True
        assert source._sso_submissions == 2
        assert await source._attempt_ut_sso_login() is False

    async def test_publisher_login_page_never_receives_ut_credentials(self, stored_credentials):
        """The page that broke 2026-08-05: Dow Jones' Factiva sign-in, with
        a real username+password form, reached through the UT proxy. It must
        be recovered by re-entry, never by typing a university password."""
        boxes = {
            "#username": FakeElement(),
            "input[type='password']": FakeElement(),
            "button[type='submit']": FakeElement(),
        }
        source = make_source(FakePage(PUBLISHER_LOGIN_URL, boxes))

        assert await source._attempt_ut_sso_login() is False
        assert boxes["#username"].filled is None
        assert boxes["input[type='password']"].filled is None
        assert source._sso_submissions == 0

    async def test_without_stored_credentials_nothing_is_attempted(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import app.auth.credentials as credentials_module

        monkeypatch.setattr(credentials_module, "load_ut_credentials", lambda: None)
        page, boxes = sso_form_page()
        source = make_source(page)
        assert await source._attempt_ut_sso_login() is False
        assert boxes["#username"].filled is None


class TestEntryReentry:
    async def test_reentry_opens_the_library_page_and_clicks_factiva(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import app.auth.factiva_login as login_module

        clicks: list[str] = []

        async def fake_click(page: object, base_url: str) -> bool:
            clicks.append(base_url)
            return True

        monkeypatch.setattr(login_module, "click_factiva_access_link", fake_click)
        page = FakePage(DEAD_END_URL)
        source = make_source(page)

        assert await source._reenter_via_entry_url() is True
        assert page.goto_calls == [ENTRY_URL]
        assert clicks == [ENTRY_URL]

        # Once per run: a second dead end does not loop back through UT.
        assert await source._reenter_via_entry_url() is False
        assert page.goto_calls == [ENTRY_URL]

    async def test_missing_access_link_reports_false(self, monkeypatch: pytest.MonkeyPatch):
        """Still on the library page with no link: nothing was achieved."""
        import app.auth.factiva_login as login_module

        async def fake_click(page: object, base_url: str) -> bool:
            return False

        monkeypatch.setattr(login_module, "click_factiva_access_link", fake_click)
        source = make_source(FakePage(DEAD_END_URL))
        assert await source._reenter_via_entry_url() is False

    async def test_self_redirecting_entry_url_counts_as_reentry(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Probed live 2026-08-10: guides.lib.utexas.edu/db/144 no longer
        renders a page carrying a Factiva link — it redirects by itself into
        EZproxy -> Factiva -> UT SSO. The navigation IS the access link.

        Reporting False for 'no link found' denied the caller its settle-window
        extension, so the UT SSO form this very redirect lands on never got the
        time to be filled on a later poll — recovery started the job and then
        refused itself the seconds to finish it.
        """
        import app.auth.factiva_login as login_module

        async def fake_click(page: object, base_url: str) -> bool:
            return False  # there is no link to click any more

        monkeypatch.setattr(login_module, "click_factiva_access_link", fake_click)

        class RedirectingPage(FakePage):
            async def goto(self, url: str, **_kwargs: object) -> None:
                self.goto_calls.append(url)
                self.url = SSO_FORM_URL  # EZproxy bounced us to UT SSO

        source = make_source(RedirectingPage(DEAD_END_URL))
        assert await source._reenter_via_entry_url() is True

    async def test_redirect_reentry_reaches_the_sso_form_it_lands_on(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """End to end, the whole point of the return value: dead end → re-entry
        → the UT SSO form the redirect lands on actually gets its one fill.

        This is the 2026-08-10 chain. While re-entry reported False the loop
        was denied its settle-window extension and stopped before this second
        attempt, so a lapsed session could not recover unattended.
        """
        import app.auth.factiva_login as login_module

        async def fake_click(page: object, base_url: str) -> bool:
            return False  # the entry page carries no link any more

        monkeypatch.setattr(login_module, "click_factiva_access_link", fake_click)

        class RedirectingPage(FakePage):
            async def goto(self, url: str, **_kwargs: object) -> None:
                self.goto_calls.append(url)
                self.url = SSO_FORM_URL

        page = RedirectingPage(DEAD_END_URL)
        # Enough window for the poll AFTER re-entry to see the SSO form.
        source = make_source(page, signin_settle_seconds=2.5)

        seen_at: list[str] = []

        async def login_when_a_form_is_present() -> bool:
            # Once per run, like the real thing: a fill that kept succeeding
            # would extend the settle window forever.
            seen_at.append(page.url)
            return page.url == SSO_FORM_URL and seen_at.count(SSO_FORM_URL) == 1

        monkeypatch.setattr(source, "_attempt_ut_sso_login", login_when_a_form_is_present)

        await source._wait_for_factiva(settle_seconds=2.5)

        # Re-entry now leads, so the first look is already the post-redirect
        # form rather than the formless dead end.
        assert SSO_FORM_URL in seen_at, (
            "after re-entry redirected to UT SSO, the form must get its fill; "
            f"only ever saw {seen_at}"
        )

    async def test_navigation_failure_is_contained(self, monkeypatch: pytest.MonkeyPatch):
        import app.auth.factiva_login as login_module

        async def fake_click(page: object, base_url: str) -> bool:
            return True

        monkeypatch.setattr(login_module, "click_factiva_access_link", fake_click)

        class ExplodingPage(FakePage):
            async def goto(self, url: str, **_kwargs: object) -> None:
                raise TimeoutError("navigation timed out")

        source = make_source(ExplodingPage(DEAD_END_URL))
        assert await source._reenter_via_entry_url() is False


class TestSessionPersistence:
    """2026-08-05: the stored login aged from the last MANUAL auth-init
    because runs restored the snapshot but never wrote it back. Successful
    runs must refresh it, or Duo eventually challenges an unattended 7 a.m.
    run and every Factiva paper drops out."""

    async def test_successful_run_saves_the_refreshed_session(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        import app.auth.session_state as session_state

        saved: list[object] = []

        async def fake_save(context: object, settings: object) -> str:
            saved.append(context)
            return "state.json"

        monkeypatch.setattr(session_state, "save_state", fake_save)
        source = make_source(FakePage(SSO_FORM_URL))
        source._reached_factiva = True

        assert await source._persist_session() is True
        assert saved, "a run that reached Factiva must persist its cookies"

    async def test_failed_run_never_overwrites_good_cookies(self, monkeypatch: pytest.MonkeyPatch):
        """A run that never got in holds a logged-out state — writing it
        would destroy the last working session."""
        import app.auth.session_state as session_state

        saved: list[object] = []

        async def fake_save(context: object, settings: object) -> str:
            saved.append(context)
            return "state.json"

        monkeypatch.setattr(session_state, "save_state", fake_save)
        source = make_source(FakePage(DEAD_END_URL))
        source._reached_factiva = False

        assert await source._persist_session() is False
        assert not saved

    async def test_save_failure_never_breaks_the_run(self, monkeypatch: pytest.MonkeyPatch):
        import app.auth.session_state as session_state

        async def exploding_save(context: object, settings: object) -> str:
            raise OSError("disk full")

        monkeypatch.setattr(session_state, "save_state", exploding_save)
        source = make_source(FakePage(SSO_FORM_URL))
        source._reached_factiva = True

        assert await source._persist_session() is False


class TestWaitLoopRecovery:
    async def test_dead_end_login_page_triggers_reentry(self, monkeypatch: pytest.MonkeyPatch):
        """The whole point: stuck on a sign-in URL that cannot be filled, the
        run re-enters through the library instead of giving up on Factiva."""
        source = make_source(FakePage(DEAD_END_URL))
        reentries: list[bool] = []

        async def no_form_login() -> bool:
            return False

        async def record_reentry() -> bool:
            reentries.append(True)
            return True

        monkeypatch.setattr(source, "_attempt_ut_sso_login", no_form_login)
        monkeypatch.setattr(source, "_reenter_via_entry_url", record_reentry)

        await source._wait_for_factiva(settle_seconds=0.05)
        assert reentries, "a formless sign-in page must fall back to library re-entry"

    async def test_publisher_login_page_triggers_reentry(self, monkeypatch: pytest.MonkeyPatch):
        """Dow Jones' sign-in wall is recovered the way the user described:
        back through https://guides.lib.utexas.edu/db/144, then Factiva."""
        source = make_source(FakePage(PUBLISHER_LOGIN_URL))
        reentries: list[bool] = []

        async def record_reentry() -> bool:
            reentries.append(True)
            return True

        monkeypatch.setattr(source, "_reenter_via_entry_url", record_reentry)
        await source._wait_for_factiva(settle_seconds=0.05)
        assert reentries, "a publisher sign-in wall must re-enter via the library"

    async def test_a_fillable_form_still_goes_through_the_library_link_first(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """This assertion is INVERTED from what it was, deliberately.

        It used to require that a fillable SSO form be signed into directly,
        without re-entering through the library. That is exactly what broke
        2026-08-23/24: the form on the bounced start URL is fillable, so it
        got filled, and the entitled chain through the UT Libraries link was
        never walked. Signing in is not the goal; reaching Factiva is, and
        only the library link carries the entitlement.
        """
        source = make_source(FakePage(SSO_FORM_URL))
        order: list[str] = []

        async def successful_login() -> bool:
            order.append("sso")
            return True

        async def record_reentry() -> bool:
            order.append("entry")
            return True

        monkeypatch.setattr(source, "_attempt_ut_sso_login", successful_login)
        monkeypatch.setattr(source, "_reenter_via_entry_url", record_reentry)

        await source._wait_for_factiva(settle_seconds=0.05)
        assert order and order[0] == "entry", f"library link must lead, got {order}"


class TestEntryLinkFirst:
    """2026-08-23/24: every lapse ended AUTH_REQUIRED with the same trace,
    `ut-sso-credentials-submitted -> entry-url-opened`, and never recovered.

    The chain presents a sign-in form TWICE: once when the proxied start URL
    bounces, and again after re-entering through the UT Libraries link. The
    old order filled the first one and spent a one-per-run credential budget
    doing it, so the second form -- the one on the path that actually reaches
    Factiva -- could never be filled. The library link is the link that
    carries the entitlement; it must be tried FIRST.
    """

    async def test_entry_link_is_tried_before_credentials(self, monkeypatch: pytest.MonkeyPatch):
        source = make_source(FakePage(DEAD_END_URL))
        order: list[str] = []

        async def sso() -> bool:
            order.append("sso")
            return False

        async def reentry() -> bool:
            order.append("entry")
            return True

        monkeypatch.setattr(source, "_attempt_ut_sso_login", sso)
        monkeypatch.setattr(source, "_reenter_via_entry_url", reentry)
        await source._wait_for_factiva(settle_seconds=0.05)
        assert order and order[0] == "entry", (
            f"the UT Libraries link must be tried first, got {order}"
        )

    async def test_credentials_can_still_be_submitted_after_reentry(self, stored_credentials):
        """The whole point: a submission on the bounced start URL must not
        exhaust the budget for the form that re-entry produces."""
        page, boxes = sso_form_page()
        source = make_source(page)
        # One submission already spent on the bounced direct URL.
        source._sso_submissions = 1
        assert await source._attempt_ut_sso_login() is True
        assert boxes["input[type='password']"].filled is not None
        assert source._sso_submissions == 2

    async def test_submissions_are_still_bounded(self, stored_credentials):
        """Bounded, so repeated submissions (and lockout) stay impossible."""
        page, _boxes = sso_form_page()
        source = make_source(page)
        source._sso_submissions = source.settings.factiva_max_sso_submissions
        assert await source._attempt_ut_sso_login() is False
        assert "sso-submission-budget-spent" in source.recovery_trace

    async def test_duo_is_waited_for_not_abandoned(self, monkeypatch: pytest.MonkeyPatch):
        """A trusted device clears Duo on its own; treating the Duo page as a
        dead sign-in wall threw that away."""
        duo = FakePage("https://api-ee0b7ac0.duosecurity.com/frame/prompt")
        source = make_source(duo, signin_settle_seconds=0.05)
        tried: list[str] = []

        async def sso() -> bool:
            tried.append("sso")
            return False

        async def reentry() -> bool:
            tried.append("entry")
            return False

        monkeypatch.setattr(source, "_attempt_ut_sso_login", sso)
        monkeypatch.setattr(source, "_reenter_via_entry_url", reentry)
        await source._wait_for_factiva(settle_seconds=0.05)
        assert tried == [], "Duo must be waited for, never recovered around"
        assert "duo-in-progress" in source.recovery_trace
