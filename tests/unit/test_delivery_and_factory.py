"""Provider factory, email delivery, and logging setup behavior."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from app.config import Settings
from app.delivery.email import send_email
from app.llm.base import LLMError
from app.llm.factory import get_provider
from app.llm.mock import MockProvider


class TestProviderFactory:
    def test_mock_provider(self):
        s = Settings(_env_file=None, llm_provider="mock")
        assert isinstance(get_provider(s), MockProvider)

    def test_default_provider_is_offline_and_needs_no_credentials(self, pristine_env: None):
        """A fresh clone with no .env must produce a brief: the default
        provider is the no-LLM extractive one, and RSS the default collector."""
        from app.llm.offline import OfflineProvider

        s = Settings(_env_file=None)
        assert s.llm_provider == "offline"
        assert s.collector == "rss"
        assert isinstance(get_provider(s), OfflineProvider)
        assert s.enable_api_providers is False
        assert s.allow_paid_api_fallback is False

    def test_api_providers_refused_when_disabled(self):
        """No silent paid-API path: anthropic/openai require explicit opt-in."""
        for name in ("anthropic", "openai"):
            s = Settings(_env_file=None, llm_provider=name, enable_api_providers=False)
            with pytest.raises(LLMError, match="ENABLE_API_PROVIDERS"):
                get_provider(s)

    def test_anthropic_without_key_fails_clearly(self):
        s = Settings(
            _env_file=None,
            llm_provider="anthropic",
            enable_api_providers=True,
            anthropic_api_key="",
        )
        with pytest.raises(LLMError, match="ANTHROPIC_API_KEY"):
            get_provider(s)

    def test_openai_without_key_fails_clearly(self):
        s = Settings(
            _env_file=None, llm_provider="openai", enable_api_providers=True, openai_api_key=""
        )
        with pytest.raises(LLMError, match="OPENAI_API_KEY"):
            get_provider(s)

    def test_anthropic_provider_constructed_with_model(self):
        s = Settings(
            _env_file=None,
            llm_provider="anthropic",
            enable_api_providers=True,
            anthropic_api_key="sk-ant-test-not-real",
            anthropic_model="test-model-name",
        )
        provider = get_provider(s)
        assert provider.name == "anthropic"
        assert provider.model == "test-model-name"

    def test_openai_provider_constructed_with_default_model(self):
        s = Settings(
            _env_file=None,
            llm_provider="openai",
            enable_api_providers=True,
            openai_api_key="sk-test-not-real",  # pragma: allowlist secret
        )
        provider = get_provider(s)
        assert provider.name == "openai"
        assert provider.model == s.resolved_openai_model


class TestEmailDelivery:
    def test_disabled_email_never_sends(self):
        s = Settings(_env_file=None, enable_email=False, smtp_host="smtp.example.com")
        with patch("smtplib.SMTP") as smtp:
            assert send_email("subject", "<p>body</p>", s) is False
            smtp.assert_not_called()

    def test_incomplete_smtp_settings_skips_send(self):
        s = Settings(_env_file=None, enable_email=True, smtp_host="")
        assert send_email("subject", "<p>body</p>", s) is False

    def test_send_success(self):
        s = Settings(
            _env_file=None,
            enable_email=True,
            smtp_host="smtp.example.com",
            smtp_username="user",
            smtp_password="mailpass-not-real",  # pragma: allowlist secret
            email_from="from@example.com",
            email_to="to@example.com",
        )
        server = MagicMock()
        with patch("smtplib.SMTP") as smtp:
            smtp.return_value.__enter__.return_value = server
            assert send_email("Dimon Brief is ready", "<p>done</p>", s) is True
        server.starttls.assert_called_once()
        server.login.assert_called_once_with("user", "mailpass-not-real")
        server.sendmail.assert_called_once()

    def test_multiple_recipients_comma_separated(self):
        s = Settings(
            _env_file=None,
            enable_email=True,
            smtp_host="smtp.example.com",
            email_from="from@example.com",
            email_to="a@example.com, b@example.com,c@example.com",
        )
        server = MagicMock()
        with patch("smtplib.SMTP") as smtp:
            smtp.return_value.__enter__.return_value = server
            assert send_email("subject", "<p>body</p>", s) is True
        _, recipients, payload = server.sendmail.call_args.args
        assert recipients == ["a@example.com", "b@example.com", "c@example.com"]
        assert "To: a@example.com, b@example.com, c@example.com" in payload

    def test_starttls_skipped_when_disabled(self):
        s = Settings(
            _env_file=None,
            enable_email=True,
            smtp_host="localhost",
            smtp_starttls=False,
            email_from="from@example.com",
            email_to="to@example.com",
        )
        server = MagicMock()
        with patch("smtplib.SMTP") as smtp:
            smtp.return_value.__enter__.return_value = server
            assert send_email("subject", "<p>body</p>", s) is True
        server.starttls.assert_not_called()

    def test_smtp_failure_returns_false(self):
        s = Settings(
            _env_file=None,
            enable_email=True,
            smtp_host="smtp.example.com",
            email_from="from@example.com",
            email_to="to@example.com",
        )
        with patch("smtplib.SMTP", side_effect=OSError("connection refused")):
            assert send_email("subject", "<p>body</p>", s) is False


class TestLoggingSetup:
    def test_setup_attaches_redaction_filters(self, app_settings):
        import logging

        import app.logging_setup as ls
        from app.security.redaction import RedactionFilter

        ls._CONFIGURED = False
        try:
            ls.setup_logging()
            root = logging.getLogger()
            assert root.handlers
            for handler in root.handlers:
                assert any(isinstance(f, RedactionFilter) for f in handler.filters)
            # Idempotent: second call does not duplicate handlers.
            count = len(root.handlers)
            ls.setup_logging()
            assert len(root.handlers) == count
        finally:
            ls._CONFIGURED = False
            logging.getLogger().handlers = []
