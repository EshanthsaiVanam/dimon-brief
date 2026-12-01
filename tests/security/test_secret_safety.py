"""Security tests: ignore rules, log redaction, LLM payload hygiene, dashboard."""

from __future__ import annotations

import logging
import subprocess

import pytest

from app.config import PROJECT_ROOT, Settings
from app.security.redaction import REDACTED, clear_registered_secrets, register_secrets


def _git_check_ignore(path: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "-q", path],
        cwd=PROJECT_ROOT,
        capture_output=True,
    )
    return result.returncode == 0


class TestGitIgnoreRules:
    @pytest.mark.parametrize(
        "path",
        [
            ".env",
            ".env.production",
            "data/browser-profile/Default/Cookies",
            "data/auth/session.json",
            "data/temp/article-123.txt",
            "data/dimon_brief.db",
            "data/briefs/dimon-brief-2026-07-27.md",
            "logs/dimon_brief.jsonl",
        ],
    )
    def test_sensitive_paths_ignored(self, path: str):
        assert _git_check_ignore(path), f"{path} must be git-ignored"

    def test_env_example_not_ignored(self):
        assert not _git_check_ignore(".env.example")

    def test_no_secret_files_tracked(self):
        result = subprocess.run(
            ["git", "ls-files"], cwd=PROJECT_ROOT, capture_output=True, text=True
        )
        tracked = result.stdout.splitlines()
        for path in tracked:
            lowered = path.lower()
            assert not lowered.startswith(".env") or lowered == ".env.example"
            assert "browser-profile" not in lowered
            assert not lowered.endswith((".db", ".sqlite", ".log"))


class TestLogRedaction:
    def teardown_method(self):
        clear_registered_secrets()

    def test_configured_secret_never_reaches_log_output(self, caplog):
        register_secrets(["ultra-secret-api-value-42"])
        logger = logging.getLogger("test.redaction")
        from app.security.redaction import RedactionFilter

        with caplog.at_level(logging.INFO):
            logger.addFilter(RedactionFilter())
            logger.info("request failed using ultra-secret-api-value-42 as key")
        assert "ultra-secret-api-value-42" not in caplog.text
        assert REDACTED in caplog.text

    def test_exception_paths_redact(self):
        from app.security.redaction import safe_error_message

        register_secrets(["exposed-token-xyz-99"])
        exc = RuntimeError("auth failed for token exposed-token-xyz-99")
        assert "exposed-token-xyz-99" not in safe_error_message(exc)


class TestLLMPayloadHygiene:
    async def test_prompt_with_cookie_rejected(self):
        from app.llm.base import PayloadRejectedError
        from app.llm.mock import MockProvider

        provider = MockProvider()
        from pydantic import BaseModel

        class S(BaseModel):
            x: str = ""

        with pytest.raises(PayloadRejectedError):
            await provider.complete_structured(
                S, "sys", "ARTICLE: text\nSet-Cookie: session=abc123456789"
            )

    async def test_prompt_with_registered_secret_rejected(self):
        from pydantic import BaseModel

        from app.llm.base import PayloadRejectedError
        from app.llm.mock import MockProvider

        register_secrets(["user-real-password-88"])
        try:
            provider = MockProvider()

            class S(BaseModel):
                x: str = ""

            with pytest.raises(PayloadRejectedError):
                await provider.complete_structured(S, "sys", "body user-real-password-88 body")
        finally:
            clear_registered_secrets()

    def test_summarization_prompts_contain_no_header_placeholders(self):
        """Prompt templates must only interpolate article text and metadata."""
        from app.summarization import prompts

        for template in (prompts.ARTICLE_SUMMARY_PROMPT, prompts.CLUSTER_SYNTHESIS_PROMPT):
            for forbidden in ("cookie", "header", "authorization", "token", "password"):
                assert forbidden not in template.lower()


class TestDashboardSecretSafety:
    def test_settings_page_never_renders_secret_values(self, app_settings, monkeypatch):
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-dashboard-test-secret")
        from app.config import get_settings

        get_settings.cache_clear()
        from fastapi.testclient import TestClient

        from app.api.server import create_app

        app = create_app()
        with TestClient(app) as client:
            response = client.get("/settings")
            assert response.status_code == 200
            assert "sk-ant-dashboard-test-secret" not in response.text
            assert "configured" in response.text

    def test_settings_repr_hides_secrets(self):
        s = Settings(_env_file=None, smtp_password="mail-secret-1", ut_password="ut-secret-2")
        blob = repr(s) + str(s)
        assert "mail-secret-1" not in blob
        assert "ut-secret-2" not in blob
