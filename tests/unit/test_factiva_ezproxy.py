"""UT Libraries → EZproxy → Factiva authentication flow (synthetic fixtures)."""

from __future__ import annotations

from app.auth.factiva_login import (
    ACCESS_LINK_SELECTORS,
    FactivaLoginResult,
    choose_access_link,
)
from app.collectors.factiva_parser import (
    PageKind,
    classify_page,
    find_database_access_links,
    is_ezproxy_factiva_url,
    is_factiva_home_url,
    is_factiva_host,
    is_ut_library_url,
    is_ut_login_url,
)
from app.config import Settings
from tests.fixtures import factiva_pages as fx


class TestConfiguredUrls:
    def test_entry_url_is_ut_database_page(self):
        settings = Settings(_env_file=None)
        assert settings.factiva_entry_url == "https://guides.lib.utexas.edu/db/144"
        assert is_ut_library_url(settings.factiva_entry_url)

    def test_start_url_is_ezproxy_factiva_home(self):
        settings = Settings(_env_file=None)
        assert (
            settings.factiva_start_url
            == "https://global-factiva-com.ezproxy.lib.utexas.edu/sb/SimpleSearch.aspx?NAPC=p"
        )
        assert is_ezproxy_factiva_url(settings.factiva_start_url)
        assert is_factiva_home_url(settings.factiva_start_url)

    def test_generic_factiva_url_is_not_used_anywhere(self):
        """The generic global.factiva.com host must not be a default."""
        from app.collectors.factiva_browser import DEFAULT_START_URL

        settings = Settings(_env_file=None)
        assert "global.factiva.com" not in settings.factiva_start_url
        assert "global.factiva.com" not in settings.factiva_entry_url
        assert "global.factiva.com" not in DEFAULT_START_URL
        assert is_ezproxy_factiva_url(DEFAULT_START_URL)


class TestUrlClassification:
    def test_ezproxy_factiva_recognized(self):
        assert is_ezproxy_factiva_url(fx.EZPROXY_FACTIVA_HOME_URL)
        assert is_factiva_host(fx.EZPROXY_FACTIVA_HOME_URL)

    def test_plain_factiva_is_host_but_not_ezproxy(self):
        assert is_factiva_host("https://snapshot.factiva.com/Pages/Index")
        assert not is_ezproxy_factiva_url("https://snapshot.factiva.com/Pages/Index")

    def test_pages_index_is_a_home_url(self):
        assert is_factiva_home_url(fx.EZPROXY_FACTIVA_HOME_URL)
        assert is_factiva_home_url(
            "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Index/"
        )

    def test_classic_newsstand_path_still_home(self):
        assert is_factiva_home_url("https://global.factiva.com/np/default.aspx")

    def test_article_path_is_not_home(self):
        assert not is_factiva_home_url(
            "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Article?an=X"
        )

    def test_ut_login_urls(self):
        assert is_ut_login_url(fx.UT_SSO_URL)
        assert is_ut_login_url(fx.EZPROXY_LOGIN_URL)
        assert is_ut_login_url("https://api-abc.duosecurity.com/frame/prompt")
        assert not is_ut_login_url(fx.EZPROXY_FACTIVA_HOME_URL)

    def test_ezproxy_login_host_without_login_path(self):
        """The live 2026-08-04 outage: EZproxy serves sign-in from the
        `login.` host and PRESERVES the requested path, so the URL contains
        no "/login" or "/menu" to match on. Missing this read as a layout
        change, which silenced both the auth report and the auto re-login."""
        assert is_ut_login_url(fx.EZPROXY_LOGIN_HOST_URL)
        assert is_ut_login_url("https://login.ezproxy.lib.utexas.edu/")
        # A proxied publisher host merely containing "login" is not sign-in:
        # EZproxy rewrites dots to dashes, so a real login host is its own label.
        assert not is_ut_login_url("https://login-example-com.ezproxy.lib.utexas.edu/Pages/Index")

    def test_credentials_only_ever_target_ut_identity_provider(self):
        """Security boundary (2026-08-05): Dow Jones serves its own Factiva
        sign-in page THROUGH the UT proxy. It matches the broad "not signed
        in" test, so the narrow one decides where a password may be typed —
        UT credentials must never be filled into a publisher's form."""
        from app.collectors.factiva_parser import is_ut_sso_form_url

        assert is_ut_sso_form_url(fx.UT_SSO_URL)
        assert is_ut_sso_form_url("https://enterprise.login.utexas.edu/idp/profile/SAML2/POST/SSO")
        assert is_ut_sso_form_url("https://idp.utexas.edu/profile/SAML2/Redirect/SSO")

        publisher_login = "https://sso-accounts-dowjones-com.ezproxy.lib.utexas.edu/login-page"
        assert is_ut_login_url(publisher_login), "still counts as 'not signed in'"
        assert not is_ut_sso_form_url(publisher_login), "but must NEVER receive credentials"

        for other in (
            fx.EZPROXY_LOGIN_HOST_URL,
            fx.EZPROXY_LOGIN_URL,
            fx.EZPROXY_FACTIVA_HOME_URL,
            fx.UT_ENTRY_URL,
            "https://api-abc.duosecurity.com/frame/prompt",
            "https://login.evil.example/utexas.edu",
            "",
        ):
            assert not is_ut_sso_form_url(other)

    def test_ut_library_url_excludes_ezproxy_host(self):
        assert is_ut_library_url(fx.UT_ENTRY_URL)
        assert not is_ut_library_url(fx.EZPROXY_FACTIVA_HOME_URL)

    def test_empty_urls_are_safe(self):
        for probe in ("", "not a url", "/relative/path"):
            assert not is_ezproxy_factiva_url(probe)
            assert not is_ut_login_url(probe)
            assert not is_factiva_home_url(probe)


class TestDatabaseAccessLinkDetection:
    def test_finds_factiva_link_on_ut_page(self):
        links = find_database_access_links(fx.ut_database_page(), base_url=fx.UT_ENTRY_URL)
        assert links
        label, href = links[0]
        assert "factiva" in label.lower() or "factiva" in href.lower()
        assert "ezproxy.lib.utexas.edu" in href

    def test_ranks_factiva_above_other_databases(self):
        links = find_database_access_links(fx.ut_database_page(), base_url=fx.UT_ENTRY_URL)
        best_href = links[0][1].lower()
        assert "factiva" in best_href
        assert "nexis" not in best_href

    def test_ignores_unrelated_navigation(self):
        links = find_database_access_links(fx.ut_database_page(), base_url=fx.UT_ENTRY_URL)
        labels = " ".join(label.lower() for label, _ in links)
        assert "ask a librarian" not in labels
        assert "library home" not in labels

    def test_relative_hrefs_made_absolute(self):
        html = """<html><body>
            <a href="/db/144/access" aria-label="Access Factiva">Access</a>
        </body></html>"""
        links = find_database_access_links(html, base_url=fx.UT_ENTRY_URL)
        assert links[0][1].startswith("https://guides.lib.utexas.edu/")

    def test_no_links_on_a_page_without_databases(self):
        assert find_database_access_links(fx.factiva_home_page()) == []

    def test_choose_access_link_helper(self):
        href = choose_access_link(fx.ut_database_page(), fx.UT_ENTRY_URL)
        assert "factiva" in href.lower()
        assert choose_access_link("<html><body>nothing</body></html>", fx.UT_ENTRY_URL) == ""

    def test_selectors_use_text_and_labels_only(self):
        """Requirement: match on visible text / accessible labels, not classes."""
        for selector in ACCESS_LINK_SELECTORS:
            assert not selector.startswith(".")
            assert "class=" not in selector


class TestPageClassificationWithUrls:
    def test_factiva_home_recognized_as_newsstand(self):
        kind = classify_page(fx.factiva_home_page(), url=fx.EZPROXY_FACTIVA_HOME_URL)
        assert kind == PageKind.NEWSSTAND

    def test_factiva_home_without_url_is_not_misread_as_article(self):
        # No URL context: the SPA shell is simply unrecognized, never an article.
        assert classify_page(fx.factiva_home_page()) != PageKind.ARTICLE

    def test_expired_session_redirect_to_ut_sso(self):
        kind = classify_page(fx.ut_sso_login_page(), url=fx.UT_SSO_URL)
        assert kind == PageKind.SSO_REDIRECT

    def test_ezproxy_login_bounce_is_sso_redirect(self):
        """Direct access bouncing to the EZproxy login endpoint => auth needed."""
        kind = classify_page(fx.ezproxy_redirect_page(), url=fx.EZPROXY_LOGIN_URL)
        assert kind == PageKind.SSO_REDIRECT

    def test_ezproxy_login_host_bounce_is_auth_not_layout(self):
        """Regression, 2026-08-04 outage: an expired proxy session landed on
        login.ezproxy.lib.utexas.edu/Pages/Index. Reading that as UNKNOWN
        reported SOURCE_LAYOUT_CHANGED and skipped the auto re-login, taking
        all four Factiva papers out of the brief for the day."""
        for page in (fx.ezproxy_redirect_page(), "<html><body>redirecting…</body></html>"):
            kind = classify_page(page, url=fx.EZPROXY_LOGIN_HOST_URL)
            assert kind == PageKind.SSO_REDIRECT
            assert kind not in (PageKind.UNKNOWN, PageKind.FACTIVA_UNRECOGNIZED)

    def test_landing_back_on_ut_database_page(self):
        kind = classify_page(fx.ut_database_page(), url=fx.UT_ENTRY_URL)
        assert kind == PageKind.UT_DATABASE_PAGE

    def test_classic_newsstand_still_classifies_without_url(self):
        assert classify_page(fx.newsstand()) == PageKind.NEWSSTAND

    def test_newsstand_with_ezproxy_url_still_newsstand(self):
        assert classify_page(fx.newsstand(), url=fx.EZPROXY_FACTIVA_HOME_URL) == PageKind.NEWSSTAND

    def test_challenge_still_wins_over_url_context(self):
        assert (
            classify_page(fx.captcha_page(), url=fx.EZPROXY_FACTIVA_HOME_URL) == PageKind.CHALLENGE
        )


class TestLoginResultModel:
    def test_defaults(self):
        result = FactivaLoginResult(ok=False)
        assert not result.ok
        assert result.final_url == ""
