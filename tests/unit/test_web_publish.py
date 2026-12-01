"""Website publisher: gates, transport failures, and subscriber merging."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import httpx

from app.config import Settings
from app.delivery.brief_email import _all_recipients
from app.delivery.web_publish import fetch_web_subscribers, publish_brief_to_web
from tests.unit.test_newsletter import SYNTHETIC_BRIEF


def _web_settings(**overrides) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "enable_web_publish": True,
        "web_publish_url": "https://brief.example.vercel.app",
        "web_upload_token": "token-not-real",  # pragma: allowlist secret
    }
    values.update(overrides)
    return Settings(**values)


class TestPublishGates:
    def test_disabled_short_circuits(self):
        result = publish_brief_to_web(
            "2026-07-29", settings=_web_settings(enable_web_publish=False)
        )
        assert result.sent is False
        assert "disabled" in result.reason

    def test_http_url_refused(self):
        settings = _web_settings(web_publish_url="http://brief.example.com")
        result = publish_brief_to_web("2026-07-29", settings=settings)
        assert result.sent is False

    def test_draft_refused_without_opt_in(self):
        with (
            patch(
                "app.delivery.brief_email.load_brief_markdown",
                return_value=(SYNTHETIC_BRIEF, "DRAFT_REVIEW_REQUIRED"),
            ),
            patch("httpx.post") as post,
        ):
            result = publish_brief_to_web("2026-07-29", settings=_web_settings())
        assert result.sent is False
        assert "DRAFT_REVIEW_REQUIRED" in result.reason
        post.assert_not_called()

    def test_published_uploads_html(self):
        response = MagicMock(status_code=200)
        with (
            patch(
                "app.delivery.brief_email.load_brief_markdown",
                return_value=(SYNTHETIC_BRIEF, "PUBLISHED"),
            ),
            patch("httpx.post", return_value=response) as post,
        ):
            result = publish_brief_to_web("2026-07-29", settings=_web_settings())
        assert result.sent is True
        call = post.call_args
        assert call.args[0] == "https://brief.example.vercel.app/api/upload"
        assert call.kwargs["json"]["date"] == "2026-07-29"
        assert "DIMON BRIEF" in call.kwargs["json"]["html"]
        assert call.kwargs["headers"]["Authorization"].startswith("Bearer ")

    def test_draft_with_opt_in_carries_banner(self):
        response = MagicMock(status_code=200)
        with (
            patch(
                "app.delivery.brief_email.load_brief_markdown",
                return_value=(SYNTHETIC_BRIEF, "DRAFT_REVIEW_REQUIRED"),
            ),
            patch("httpx.post", return_value=response) as post,
        ):
            result = publish_brief_to_web("2026-07-29", allow_draft=True, settings=_web_settings())
        assert result.sent is True
        assert "DRAFT — REVIEW REQUIRED" in post.call_args.kwargs["json"]["html"]

    def test_network_failure_is_contained(self):
        with (
            patch(
                "app.delivery.brief_email.load_brief_markdown",
                return_value=(SYNTHETIC_BRIEF, "PUBLISHED"),
            ),
            patch("httpx.post", side_effect=httpx.ConnectError("down")),
        ):
            result = publish_brief_to_web("2026-07-29", settings=_web_settings())
        assert result.sent is False
        assert "ConnectError" in result.reason


class TestSubscribers:
    def test_fetch_returns_emails(self):
        response = MagicMock(status_code=200)
        response.json.return_value = {"emails": ["a@example.com", "b@example.com", 42]}
        response.raise_for_status.return_value = None
        with patch("httpx.get", return_value=response):
            assert fetch_web_subscribers(_web_settings()) == [
                "a@example.com",
                "b@example.com",
            ]

    def test_fetch_failure_returns_empty(self):
        with patch("httpx.get", side_effect=httpx.ConnectError("down")):
            assert fetch_web_subscribers(_web_settings()) == []

    def test_recipients_merge_dedupes(self):
        settings = _web_settings(enable_email=True, email_to="owner@example.com, a@example.com")
        with patch(
            "app.delivery.web_publish.fetch_web_subscribers",
            return_value=["a@example.com", "new@example.com"],
        ):
            merged = _all_recipients(settings, include_subscribers=True)
        assert merged == ["owner@example.com", "a@example.com", "new@example.com"]

    def test_draft_sends_exclude_subscribers(self):
        settings = _web_settings(enable_email=True, email_to="owner@example.com")
        with patch("app.delivery.web_publish.fetch_web_subscribers") as fetch:
            merged = _all_recipients(settings, include_subscribers=False)
        assert merged == ["owner@example.com"]
        fetch.assert_not_called()
