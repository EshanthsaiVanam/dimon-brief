"""Browser session persistence across processes.

UT SSO and EZproxy issue session cookies, which Chromium drops on close. These
tests cover saving them during auth-init and restoring them for collection —
the reason doctor previously bounced to the IdP right after a successful login.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.auth.session_state import (
    clear_state,
    load_cookies,
    save_state,
    seed_context,
    state_path,
    summarize_cookies,
)
from app.collectors.factiva_parser import PageKind, classify_page, is_saml_in_flight
from tests.conftest import make_claude_settings
from tests.fixtures import factiva_pages as fx

# A session cookie looks like this in Playwright's storage_state: expires -1.
SESSION_COOKIE = {
    "name": "ezproxy",
    "value": "SECRET-SESSION-VALUE",
    "domain": ".ezproxy.lib.utexas.edu",
    "path": "/",
    "expires": -1,
    "httpOnly": True,
    "secure": True,
    "sameSite": "Lax",
}
IDP_COOKIE = {
    "name": "shib_idp_session",
    "value": "ANOTHER-SECRET",
    "domain": "enterprise.login.utexas.edu",
    "path": "/",
    "expires": -1,
}


class FakeContext:
    """Minimal stand-in for a Playwright BrowserContext."""

    def __init__(self, cookies: list[dict] | None = None, fail: bool = False) -> None:
        self.cookies = cookies or []
        self.added: list[dict] = []
        self.fail = fail

    async def storage_state(self, path: str | None = None) -> dict:
        if self.fail:
            raise RuntimeError("storage_state unavailable")
        payload = {"cookies": self.cookies, "origins": []}
        if path:
            Path(path).write_text(json.dumps(payload), encoding="utf-8")
        return payload

    async def add_cookies(self, cookies: list[dict]) -> None:
        if self.fail:
            raise RuntimeError("add_cookies failed")
        self.added.extend(cookies)


def settings_for(tmp_path: Path):
    """Isolated settings: the state file must never touch the real data/auth."""
    return make_claude_settings(
        "claude",
        browser_profile_dir=tmp_path / "profile",
        auth_dir=tmp_path / "auth",
    )


class TestSaveAndLoad:
    async def test_round_trip_preserves_session_cookies(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        context = FakeContext([SESSION_COOKIE, IDP_COOKIE])

        path = await save_state(context, settings)
        assert path is not None and path.exists()

        cookies = load_cookies(settings)
        assert len(cookies) == 2
        # Session cookies (expires == -1) must survive — that is the whole point.
        assert any(c["expires"] == -1 for c in cookies)
        assert {c["name"] for c in cookies} == {"ezproxy", "shib_idp_session"}

    def test_missing_state_file_is_not_an_error(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert load_cookies(settings_for(tmp_path)) == []

    def test_corrupt_state_file_is_ignored(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        path = state_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{not json", encoding="utf-8")
        assert load_cookies(settings) == []

    def test_malformed_entries_filtered(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        path = state_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"cookies": [SESSION_COOKIE, {"name": "x"}, "junk", {}]}),
            encoding="utf-8",
        )
        assert [c["name"] for c in load_cookies(settings)] == ["ezproxy"]

    async def test_save_failure_is_handled(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        assert await save_state(FakeContext(fail=True), settings_for(tmp_path)) is None

    def test_state_lives_in_the_ignored_auth_directory(self):
        """The default location is data/auth/, which is git-ignored and
        denied to coding agents."""
        from app.config import Settings

        path = state_path(Settings(_env_file=None))
        assert path.parent.name == "auth"
        assert path.parent.parent.name == "data"

    async def test_clear_state(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        await save_state(FakeContext([SESSION_COOKIE]), settings)
        assert clear_state(settings) is True
        assert load_cookies(settings) == []
        assert clear_state(settings) is False


class TestSeeding:
    async def test_cookies_restored_into_context(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        await save_state(FakeContext([SESSION_COOKIE, IDP_COOKIE]), settings)

        fresh = FakeContext()
        assert await seed_context(fresh, settings) == 2
        assert {c["name"] for c in fresh.added} == {"ezproxy", "shib_idp_session"}

    async def test_seeding_without_saved_state(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        fresh = FakeContext()
        assert await seed_context(fresh, settings_for(tmp_path)) == 0
        assert fresh.added == []

    async def test_seeding_failure_is_survivable(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        await save_state(FakeContext([SESSION_COOKIE]), settings)
        assert await seed_context(FakeContext(fail=True), settings) == 0


class TestCookieScoping:
    """Only the UT/Factiva login cookies are persisted — a browser profile
    carries hundreds of unrelated advertising cookies."""

    def test_irrelevant_cookies_filtered(self):
        from app.auth.session_state import filter_cookies

        cookies = [
            SESSION_COOKIE,
            IDP_COOKIE,
            {"name": "ad", "value": "x", "domain": ".33across.com"},
            {"name": "track", "value": "y", "domain": "1rx.io"},
            {"name": "dj", "value": "z", "domain": ".factiva.com"},
        ]
        kept = {c["name"] for c in filter_cookies(cookies)}
        assert kept == {"ezproxy", "shib_idp_session", "dj"}

    async def test_save_persists_only_relevant_cookies(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        context = FakeContext(
            [SESSION_COOKIE, {"name": "ad", "value": "x", "domain": ".doubleclick.net"}]
        )
        await save_state(context, settings)
        names = {c["name"] for c in load_cookies(settings)}
        assert names == {"ezproxy"}

    async def test_nothing_saved_when_no_relevant_cookies(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        context = FakeContext([{"name": "ad", "value": "x", "domain": ".adserver.example"}])
        assert await save_state(context, settings) is None
        assert load_cookies(settings) == []

    def test_legacy_broad_state_file_is_filtered_on_read(self, tmp_path, monkeypatch):
        """A state file written before scoping must not re-seed junk."""
        monkeypatch.chdir(tmp_path)
        settings = settings_for(tmp_path)
        path = state_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(
                {
                    "cookies": [
                        SESSION_COOKIE,
                        {"name": "ad", "value": "x", "domain": ".33across.com"},
                    ]
                }
            ),
            encoding="utf-8",
        )
        assert [c["name"] for c in load_cookies(settings)] == ["ezproxy"]


class TestNoValueLeakage:
    def test_summary_never_includes_cookie_values(self):
        summary = summarize_cookies([SESSION_COOKIE, IDP_COOKIE])
        assert "SECRET-SESSION-VALUE" not in summary
        assert "ANOTHER-SECRET" not in summary
        assert "2 cookies" in summary
        assert "ezproxy.lib.utexas.edu" in summary

    def test_empty_summary(self):
        assert summarize_cookies([]) == "no saved cookies"

    async def test_save_logs_no_cookie_values(self, tmp_path, monkeypatch, caplog):
        import logging

        monkeypatch.chdir(tmp_path)
        with caplog.at_level(logging.DEBUG):
            await save_state(FakeContext([SESSION_COOKIE]), settings_for(tmp_path))
        assert "SECRET-SESSION-VALUE" not in caplog.text


class TestSamlInFlight:
    def test_auto_submitting_saml_form_detected(self):
        html = """<html><body onload="document.forms[0].submit()">
            <form method="post" action="https://sp.example/acs">
              <input type="hidden" name="SAMLResponse" value="base64blob">
              <input type="hidden" name="RelayState" value="rs">
            </form>
            <script>document.forms[0].submit();</script>
            <noscript>JavaScript is disabled. Click Continue.</noscript>
        </body></html>"""
        assert is_saml_in_flight(html)

    def test_login_form_is_not_in_flight(self):
        """A page asking for credentials is a real wall, not a handshake."""
        html = """<html><body>
            <form method="post">
              <input type="hidden" name="SAMLRequest" value="blob">
              <input name="eid"><input type="password" name="password">
            </form></body></html>"""
        assert not is_saml_in_flight(html)
        # And the real UT sign-in page classifies as an auth wall.
        assert classify_page(fx.ut_sso_login_page(), url=fx.UT_SSO_URL) == PageKind.SSO_REDIRECT

    def test_ordinary_pages_are_not_in_flight(self):
        assert not is_saml_in_flight(fx.factiva_home_page())
        assert not is_saml_in_flight(fx.newsstand())
        assert not is_saml_in_flight("")

    def test_ut_sso_login_page_is_not_in_flight(self):
        assert not is_saml_in_flight(fx.ut_sso_login_page())
