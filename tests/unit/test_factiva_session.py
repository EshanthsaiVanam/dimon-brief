"""Session verification across multiple browser pages.

Regression coverage for the doctor bug: auth-init succeeded, but doctor
inspected only the originally opened page and treated a hostname difference
as AUTH_REQUIRED.
"""

from __future__ import annotations

from app.collectors.factiva_parser import PageKind, has_factiva_markers
from app.collectors.factiva_session import (
    CANONICAL_FACTIVA_HOST,
    PageObservation,
    SessionStatus,
    classify_session,
    format_diagnostics,
    is_valid_factiva_host,
    sanitize_url,
    select_factiva_page,
)
from tests.fixtures import factiva_pages as fx

BLANK = ("about:blank", "<html><body></body></html>")
CANONICAL_URL = fx.EZPROXY_FACTIVA_HOME_URL
ALT_EZPROXY_URL = "https://global-factiva-com.ezproxy.lib.utexas.edu/Pages/Index"
UNPROXIED_URL = "https://snapshot.factiva.com/Pages/Index"


def pages(*items: tuple[str, str]) -> list[PageObservation]:
    return [PageObservation(url=url, html=html, index=i) for i, (url, html) in enumerate(items)]


class TestSanitization:
    def test_only_host_and_path_are_exposed(self):
        url = f"https://{CANONICAL_FACTIVA_HOST}/Pages/Index?sessionId=SECRET&token=ABC#frag"
        safe = sanitize_url(url)
        assert safe == f"{CANONICAL_FACTIVA_HOST}/Pages/Index"
        for leak in ("SECRET", "ABC", "sessionId", "token", "?", "#"):
            assert leak not in safe

    def test_blank_url(self):
        assert sanitize_url("") == "(blank)"

    def test_diagnostics_never_leak_query_strings(self):
        verdict = classify_session(
            pages((f"{CANONICAL_URL}?sessionId=SECRET", fx.factiva_home_page()))
        )
        assert "SECRET" not in "\n".join(format_diagnostics(verdict))


class TestHostRecognition:
    def test_canonical_host(self):
        assert is_valid_factiva_host(CANONICAL_URL)

    def test_alternate_ezproxy_factiva_host(self):
        """A different UT EZproxy host naming Factiva is still valid."""
        assert is_valid_factiva_host(ALT_EZPROXY_URL)
        assert is_valid_factiva_host("https://factiva-com.ezproxy.lib.utexas.edu/Pages/Search")

    def test_unproxied_factiva_host(self):
        assert is_valid_factiva_host(UNPROXIED_URL)

    def test_unrelated_hosts_rejected(self):
        assert not is_valid_factiva_host("https://guides.lib.utexas.edu/db/144")
        assert not is_valid_factiva_host("https://example.com/Pages/Index")
        assert not is_valid_factiva_host("")


class TestFactivaMarkers:
    def test_home_shell_has_markers(self):
        assert has_factiva_markers(fx.factiva_home_page())

    def test_classic_newsstand_has_markers(self):
        assert has_factiva_markers(fx.newsstand())

    def test_ut_page_is_not_factiva_app(self):
        # The UT page mentions Factiva, but only as a link target — that is
        # enough for marker detection, so the URL check must disambiguate.
        assert classify_session(pages((fx.UT_ENTRY_URL, fx.ut_database_page()))).status == (
            SessionStatus.AUTH_REQUIRED
        )

    def test_blank_page_has_no_markers(self):
        assert not has_factiva_markers("")
        assert not has_factiva_markers("<html><body>hello</body></html>")


class TestPageSelection:
    def test_factiva_in_second_tab_is_selected(self):
        observed = pages(BLANK, (CANONICAL_URL, fx.factiva_home_page()))
        selected = select_factiva_page(observed)
        assert selected is not None
        assert selected.index == 1

    def test_popup_replacing_original_page(self):
        """Original tab left on the UT page; the popup holds Factiva."""
        observed = pages(
            (fx.UT_ENTRY_URL, fx.ut_database_page()),
            (CANONICAL_URL, fx.newsstand()),
        )
        selected = select_factiva_page(observed)
        assert selected is not None
        assert selected.index == 1
        assert classify_session(observed).status == SessionStatus.AUTHENTICATED

    def test_alternate_ezproxy_host_selected(self):
        observed = pages(BLANK, (ALT_EZPROXY_URL, fx.factiva_home_page()))
        verdict = classify_session(observed)
        assert verdict.status == SessionStatus.AUTHENTICATED
        assert verdict.selected_index == 1

    def test_prefers_usable_factiva_page_over_blank_factiva_tab(self):
        observed = pages(
            (CANONICAL_URL, "<html><head><title>Factiva</title></head><body></body></html>"),
            (CANONICAL_URL, fx.newsstand()),
        )
        assert select_factiva_page(observed).index == 1

    def test_no_factiva_page(self):
        assert select_factiva_page(pages(BLANK)) is None


class TestSessionClassification:
    def test_authenticated_single_page(self):
        verdict = classify_session(pages((CANONICAL_URL, fx.factiva_home_page())))
        assert verdict.status == SessionStatus.AUTHENTICATED
        assert verdict.ok
        assert verdict.selected_location.startswith(CANONICAL_FACTIVA_HOST)

    def test_hostname_difference_alone_is_not_auth_required(self):
        """The reported bug: a non-canonical host must not mean AUTH_REQUIRED."""
        for url in (ALT_EZPROXY_URL, UNPROXIED_URL):
            verdict = classify_session(pages((url, fx.factiva_home_page())))
            assert verdict.status == SessionStatus.AUTHENTICATED, url

    def test_authenticated_but_unfamiliar_dom_is_layout_changed(self):
        """Signed in, on a Factiva route we do not recognize: layout, not auth."""
        workspace_url = f"https://{CANONICAL_FACTIVA_HOST}/Pages/Workspace"
        verdict = classify_session(pages((workspace_url, fx.changed_dom_page())))
        assert verdict.status == SessionStatus.LAYOUT_CHANGED
        assert verdict.status != SessionStatus.AUTH_REQUIRED
        assert verdict.selected_kind == PageKind.FACTIVA_UNRECOGNIZED

    def test_home_route_with_sparse_shell_still_authenticated(self):
        """/Pages/Index with Factiva branding is a valid landing page."""
        verdict = classify_session(pages((CANONICAL_URL, fx.changed_dom_page())))
        assert verdict.status == SessionStatus.AUTHENTICATED

    def test_real_ut_sso_redirect_is_auth_required(self):
        verdict = classify_session(pages((fx.UT_SSO_URL, fx.ut_sso_login_page())))
        assert verdict.status == SessionStatus.AUTH_REQUIRED

    def test_ezproxy_login_bounce_is_auth_required(self):
        verdict = classify_session(pages((fx.EZPROXY_LOGIN_URL, fx.ezproxy_redirect_page())))
        assert verdict.status == SessionStatus.AUTH_REQUIRED

    def test_ut_database_page_is_auth_required(self):
        verdict = classify_session(pages((fx.UT_ENTRY_URL, fx.ut_database_page())))
        assert verdict.status == SessionStatus.AUTH_REQUIRED

    def test_explicit_factiva_signin_page_is_auth_required(self):
        verdict = classify_session(pages((CANONICAL_URL, fx.login_page())))
        assert verdict.status == SessionStatus.AUTH_REQUIRED

    def test_auth_page_in_one_tab_does_not_beat_live_factiva_in_another(self):
        observed = pages(
            (fx.UT_SSO_URL, fx.ut_sso_login_page()),
            (CANONICAL_URL, fx.newsstand()),
        )
        assert classify_session(observed).status == SessionStatus.AUTHENTICATED

    def test_nothing_recognizable(self):
        verdict = classify_session(pages(BLANK))
        assert verdict.status == SessionStatus.UNREACHABLE
        assert verdict.selected_index is None

    def test_empty_page_list(self):
        verdict = classify_session([])
        assert verdict.status == SessionStatus.UNREACHABLE
        assert verdict.page_locations == []


class TestDiagnostics:
    def test_reports_page_count_locations_and_selection(self):
        observed = pages(BLANK, (CANONICAL_URL, fx.factiva_home_page()))
        lines = format_diagnostics(classify_session(observed))
        text = "\n".join(lines)
        assert "Open pages: 2" in text
        assert "[0] about:blank" in text or "[0] " in text
        assert CANONICAL_FACTIVA_HOST in text
        assert "selected as Factiva" in text
        assert "Classification: AUTHENTICATED" in text

    def test_reports_when_no_page_selected(self):
        text = "\n".join(format_diagnostics(classify_session(pages(BLANK))))
        assert "no page selected as Factiva" in text
        assert "Classification: UNREACHABLE" in text

    def test_auth_redirect_is_not_labelled_as_factiva(self):
        """On an auth wall the selected page is the redirect target; saying
        'selected as Factiva' would misdescribe it."""
        idp = "https://enterprise.login.utexas.edu/idp/profile/SAML2/POST/SSO"
        text = "\n".join(format_diagnostics(classify_session(pages((idp, fx.ut_sso_login_page())))))
        assert "<-- selected" in text
        assert "selected as Factiva" not in text
        assert "Classification: AUTH_REQUIRED" in text
