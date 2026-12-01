"""The route into Factiva, as the user walks it (confirmed 2026-09-28).

1. Open the UT Libraries link. It redirects by itself — no link to click —
   through UT sign-in (credentials when asked, Duo when asked) and lands on
   the Factiva Search page.
2. From there, Home (``/sb/SimpleSearch.aspx?NAPC=p``) is the Newsstand:
   WSJ, NYT and WaPo are read off it.
3. The FT is collected from Search (``/sb/default.aspx?NAPC=S``).

The old default started at ``snapshot-factiva-com…/Pages/Index`` and used it
again to "restore the Newsstand". That was never the route in, and it is the
step the user identified as where collection went wrong.
"""

from __future__ import annotations

import pytest

from app.collectors.factiva import FactivaCollector, second_factor_blocked
from app.collectors.factiva_parser import is_ezproxy_factiva_url, is_factiva_home_url
from app.collectors.factiva_session import SessionStatus, SessionVerdict
from app.config import Settings
from tests.fixtures import factiva_pages as fx
from tests.fixtures.factiva_source import FixtureFactivaSource
from tests.unit.test_factiva_auth_recovery import ENTRY_URL, FakePage, make_source

NEWSSTAND_URL = "https://global-factiva-com.ezproxy.lib.utexas.edu/sb/SimpleSearch.aspx?NAPC=p"
SEARCH_URL = "https://global-factiva-com.ezproxy.lib.utexas.edu/sb/default.aspx?NAPC=S"


class TestConfiguredRoute:
    def test_newsstand_is_the_home_link(self):
        settings = Settings(_env_file=None)
        assert settings.factiva_start_url == NEWSSTAND_URL
        assert is_ezproxy_factiva_url(settings.factiva_start_url)
        assert is_factiva_home_url(settings.factiva_start_url)

    def test_search_is_the_search_link(self):
        assert Settings(_env_file=None).factiva_search_url == SEARCH_URL

    def test_snapshot_host_is_no_longer_a_default(self):
        from app.collectors.factiva_browser import DEFAULT_START_URL

        assert "snapshot-factiva" not in Settings(_env_file=None).factiva_start_url
        assert "snapshot-factiva" not in DEFAULT_START_URL


def _verdict(selected: int | None) -> SessionVerdict:
    return SessionVerdict(
        status=SessionStatus.AUTHENTICATED if selected is not None else SessionStatus.AUTH_REQUIRED,
        selected_index=selected,
    )


def _no_render_waits(source, monkeypatch: pytest.MonkeyPatch, reached: bool) -> None:
    async def wait(*_args, **_kwargs) -> None:
        return None

    async def focus() -> SessionVerdict:
        return _verdict(0 if reached else None)

    async def no_pace() -> None:
        return None

    monkeypatch.setattr(source, "_wait_for_factiva", wait)
    monkeypatch.setattr(source, "focus_factiva_page", focus)
    monkeypatch.setattr(source, "_await_render", wait)
    monkeypatch.setattr(source, "_pace", no_pace)


class TestEntryFlow:
    async def test_library_link_first_then_the_newsstand(self, monkeypatch: pytest.MonkeyPatch):
        page = FakePage("about:blank")
        source = make_source(page)
        _no_render_waits(source, monkeypatch, reached=True)

        await source.open_start_page()

        assert page.goto_calls[0] == ENTRY_URL, "every session starts at the library link"
        assert page.goto_calls[-1] == NEWSSTAND_URL
        assert not any("snapshot-factiva" in url for url in page.goto_calls)

    async def test_no_newsstand_navigation_when_sign_in_failed(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        page = FakePage("about:blank")
        source = make_source(page)
        _no_render_waits(source, monkeypatch, reached=False)

        await source.open_start_page()

        assert page.goto_calls == [ENTRY_URL]

    async def test_the_library_link_is_not_reopened_by_recovery(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The entry link was just walked; recovery goes straight to the form
        the redirect landed on instead of reloading the library page."""
        page = FakePage("about:blank")
        source = make_source(page)
        _no_render_waits(source, monkeypatch, reached=True)

        await source.open_start_page()

        assert await source._reenter_via_entry_url() is False


class TestDuoAlert:
    def test_blocked_only_when_duo_seen_and_factiva_never_reached(self):
        assert second_factor_blocked(["entry-url-opened", "duo-in-progress"], connected=False)
        assert not second_factor_blocked(["duo-in-progress", "factiva-reached"], connected=True)
        assert not second_factor_blocked(["ut-sso-credentials-submitted"], connected=False)
        assert not second_factor_blocked([], connected=False)

    async def test_duo_stop_sends_one_alert(self, monkeypatch: pytest.MonkeyPatch):
        sent: list[tuple[str, str]] = []

        def fake_alert(kind: str, title: str, body: str, settings=None):
            sent.append((kind, title))
            return None

        import app.scheduler.alerts as alerts

        monkeypatch.setattr(alerts, "emit_alert_once", fake_alert)
        source = FixtureFactivaSource(start_page=fx.login_page())
        source.recovery_trace = ["duo-in-progress"]  # type: ignore[attr-defined]
        engine = FactivaCollector(Settings(_env_file=None), page_source=source)

        for key in ("wsj", "nyt", "wapo", "ft"):
            result = await engine.results_for(key)
            assert not result.ok

        assert [kind for kind, _ in sent] == ["factiva-duo"]

    async def test_no_alert_when_duo_cleared_on_its_own(self, monkeypatch: pytest.MonkeyPatch):
        sent: list[str] = []
        import app.scheduler.alerts as alerts

        monkeypatch.setattr(alerts, "emit_alert_once", lambda kind, *a, **k: sent.append(kind))
        source = FixtureFactivaSource(start_page=fx.login_page())
        source.recovery_trace = ["ut-sso-credentials-submitted"]  # type: ignore[attr-defined]
        engine = FactivaCollector(Settings(_env_file=None), page_source=source)

        await engine.results_for("wsj")

        assert sent == []


class TestAlertOncePerDay:
    def test_second_alert_of_the_same_kind_is_suppressed(
        self, tmp_path, monkeypatch: pytest.MonkeyPatch
    ):
        import app.scheduler.alerts as alerts

        settings = Settings(_env_file=None, alerts_dir=str(tmp_path), enable_email=False)
        monkeypatch.setattr(alerts, "_toast", lambda *_a: False)

        first = alerts.emit_alert_once("factiva-duo", "Duo", "approve", settings)
        second = alerts.emit_alert_once("factiva-duo", "Duo", "approve", settings)

        assert first is not None
        assert second is None
        assert len(list(tmp_path.glob("alert-*-factiva-duo.txt"))) == 1


class TestSecondFactorWaitIsBounded:
    async def test_a_prompt_nobody_approves_ends_the_wait(self):
        """Live 2026-09-28: the Duo branch pushed the deadline forward on
        every poll, so an unapproved prompt held the run forever and the
        Duo email could never go out. One extension, then give up."""
        import asyncio

        duo = FakePage("https://api-ee0b7ac0.duosecurity.com/frame/v4/auth/prompt")
        # Longer than one 1s poll, as live (90s): each poll re-extended it.
        source = make_source(duo, signin_settle_seconds=2.0)

        await asyncio.wait_for(source._wait_for_factiva(settle_seconds=0.2), timeout=10)

        assert "duo-in-progress" in source.recovery_trace


class TestViewAllClick:
    """Live 2026-09-28: View All navigates the same tab to the /ha/ results
    page and its rows render in ~10s, but a plain click() waits on that
    navigation and timed out after 90s — so every section kept only the
    column's five rows. The click must not wait; the rows are waited for —
    on the RESULTS page: counted too early, the Newsstand's own rows (all
    papers) were read as the View All ("31 rows after 0s", 26 foreign)."""

    RESULTS_URL = "https://global-factiva-com.ezproxy.lib.utexas.edu/ha/default.aspx#./!"

    def _source(self, monkeypatch: pytest.MonkeyPatch, navigates: bool):
        page = FakePage(NEWSSTAND_URL)
        results_url = self.RESULTS_URL

        class NavigatingLink:
            def __init__(self) -> None:
                self.kwargs: dict[str, object] = {}

            async def click(self, **kwargs: object) -> None:
                self.kwargs = kwargs
                if not kwargs.get("no_wait_after"):
                    raise TimeoutError("waiting for scheduled navigations to finish")
                if navigates:
                    page.url = results_url

        link = NavigatingLink()

        class Handle:
            def as_element(self) -> NavigatingLink:
                return link

        class Select:
            async def evaluate_handle(self, _js: str) -> Handle:
                return Handle()

        source = make_source(page)
        source.settings.factiva_section_switch_wait_seconds = 0.3
        waited: list[bool] = []

        async def find_select(*_a: object) -> Select:
            return Select()

        async def rows(*_a: object, **_k: object) -> int:
            waited.append(True)
            return 14

        async def settle() -> str:
            return "<html>view all</html>"

        async def no_pace() -> None:
            return None

        monkeypatch.setattr(source, "_find_select", find_select)
        monkeypatch.setattr(source, "_await_search_rows", rows)
        monkeypatch.setattr(source, "_settle", settle)
        monkeypatch.setattr(source, "_pace", no_pace)
        return source, link, waited

    async def test_click_does_not_wait_on_the_navigation(self, monkeypatch: pytest.MonkeyPatch):
        source, link, waited = self._source(monkeypatch, navigates=True)

        assert await source.open_view_all("wapo") == "<html>view all</html>"
        assert link.kwargs.get("no_wait_after") is True
        assert waited, "the results rows must be waited for after the click"

    async def test_the_newsstand_is_never_read_as_the_view_all(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        source, _link, waited = self._source(monkeypatch, navigates=False)

        assert await source.open_view_all("wapo") is None
        assert not waited, "rows on the unchanged Newsstand are not View All rows"


async def no_pace_sleep(*_a: object) -> None:
    return None
