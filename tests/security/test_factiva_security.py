"""Security guarantees for Factiva ingestion."""

from __future__ import annotations

import logging
import subprocess

import pytest

from app.collectors.factiva import FactivaCollector
from app.config import PROJECT_ROOT
from app.domain.enums import ErrorCategory
from tests.fixtures import factiva_pages as fx
from tests.integration.test_factiva_collector import (
    SelectAllProvider,
    build_source,
    factiva_settings,
)


class TestNoCredentialHandling:
    def test_no_ut_credentials_in_env_example(self):
        text = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
        # Institutional credentials live only in the OS keyring (auth-store);
        # the template must not even offer a place to put them.
        for forbidden in (
            "UT_EID",
            "UT_PASSWORD",
            "ALLOW_ENV_PASSWORD_LOGIN",
            "FACTIVA_USERNAME",
            "FACTIVA_PASSWORD",
            "DUO_",
            "UT_DUO",
        ):
            assert forbidden not in text

    def test_factiva_modules_never_reference_credentials(self):
        """No Factiva code path reads a password, EID, or Duo code."""
        for name in ("factiva.py", "factiva_browser.py", "factiva_parser.py"):
            source = (PROJECT_ROOT / "app" / "collectors" / name).read_text(encoding="utf-8")
            lowered = source.lower()
            for forbidden in ("ut_password", "ut_eid", "duo_", "get_secret_value"):
                assert forbidden not in lowered, f"{name} must not touch credentials"

    def test_no_stealth_automation(self):
        for name in ("factiva_browser.py", "factiva.py"):
            source = (PROJECT_ROOT / "app" / "collectors" / name).read_text(encoding="utf-8")
            # "ezproxy" is UT's legitimate library proxy, not proxy rotation.
            lowered = source.lower().replace("ezproxy", "")
            for forbidden in (
                "stealth",
                "undetected",
                "webdriver",
                "user-agent",
                "user_agent",
                "proxy=",
                "proxy_server",
                "--proxy",
                "navigator.",
            ):
                assert forbidden not in lowered, f"{name} must not use {forbidden}"

    def test_auth_flow_has_no_credential_entry(self):
        """The UT/EZproxy login flow must only click a link and wait."""
        source = (PROJECT_ROOT / "app" / "auth" / "factiva_login.py").read_text(encoding="utf-8")
        lowered = source.lower()
        # Playwright input APIs and credential names — none may appear.
        for forbidden in (
            ".fill(",
            ".type(",
            ".press(",
            "keyboard",
            "ut_eid",
            "get_secret_value",
            "duo_",
        ):
            assert forbidden not in lowered, f"factiva_login.py must not reference {forbidden}"


class TestBlockingPagesStopSafely:
    @pytest.mark.parametrize(
        ("page", "expected"),
        [
            (fx.captcha_page(), ErrorCategory.ACCESS_DENIED),
            (fx.access_denied_page(), ErrorCategory.ACCESS_DENIED),
            (fx.login_page(), ErrorCategory.AUTH_REQUIRED),
            (fx.sso_redirect_page(), ErrorCategory.AUTH_REQUIRED),
        ],
    )
    async def test_no_further_requests_after_block(self, page, expected):
        source = build_source(start_page=page)
        engine = FactivaCollector(factiva_settings(), source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.error_category == expected
        # Nothing is retried or probed after a blocking page.
        assert source.requested_urls == []
        assert source.section_calls == []


class TestNoLeaks:
    async def test_article_text_not_logged(self, caplog):
        engine = FactivaCollector(factiva_settings(), build_source(), provider=SelectAllProvider())
        with caplog.at_level(logging.DEBUG):
            await engine.results_for("wsj")
        assert "Officials said the decision followed" not in caplog.text

    async def test_stats_contain_no_article_text(self):
        engine = FactivaCollector(factiva_settings(), build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        blob = engine.stats.model_dump_json()
        assert "Officials said the decision followed" not in blob
        # Only counts, dates, section names, and safe errors are recorded.
        assert "listings_after_dedupe" in blob

    async def test_selection_prompts_exclude_body_text(self):
        provider = SelectAllProvider()
        engine = FactivaCollector(factiva_settings(), build_source(), provider=provider)
        await engine.results_for("wsj")
        for prompt in provider.prompts:
            assert "Officials said the decision followed" not in prompt

    def test_fixtures_contain_no_real_publisher_content(self):
        """Fixtures must be synthetic: no real article text may be committed."""
        text = (PROJECT_ROOT / "tests" / "fixtures" / "factiva_pages.py").read_text(
            encoding="utf-8"
        )
        assert "invented for testing" in text
        # The one publisher-looking URL is a synthetic wsj.com path used to
        # prove publisher-URL extraction, with an obviously fake slug.
        assert "abc123" in text

    def test_saved_session_state_is_ignored_and_agent_denied(self):
        """The cookie snapshot is as sensitive as the browser profile."""
        import json as _json

        ignored = subprocess.run(
            ["git", "check-ignore", "-q", "data/auth/factiva_state.json"],
            cwd=PROJECT_ROOT,
            capture_output=True,
        )
        assert ignored.returncode == 0, "saved session state must be git-ignored"
        settings = _json.loads((PROJECT_ROOT / ".claude" / "settings.json").read_text())
        deny = " ".join(settings["permissions"]["deny"])
        assert "data/auth" in deny

    def test_session_state_never_committed(self):
        result = subprocess.run(
            ["git", "ls-files"], cwd=PROJECT_ROOT, capture_output=True, text=True
        )
        for path in result.stdout.splitlines():
            assert "factiva_state" not in path.lower()
            assert not path.lower().startswith("data/auth")

    def test_no_factiva_html_dumps_tracked(self):
        result = subprocess.run(
            ["git", "ls-files"], cwd=PROJECT_ROOT, capture_output=True, text=True
        )
        for path in result.stdout.splitlines():
            lowered = path.lower()
            if lowered.endswith((".html", ".htm")):
                assert "factiva" not in lowered, f"real Factiva page committed: {path}"
