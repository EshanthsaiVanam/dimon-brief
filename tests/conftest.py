"""Shared test fixtures: isolated settings + fresh SQLite DB per test, and a
fake Claude Code CLI executable for provider tests (no subscription usage)."""

from __future__ import annotations

import os
import smtplib
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from app.config import Settings, get_settings
from app.database.engine import init_database, reset_engine_for_tests
from app.security.redaction import clear_registered_secrets

FIXTURES_DIR = Path(__file__).parent / "fixtures"

_LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


@pytest.fixture(autouse=True)
def _no_external_smtp(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test may ever open a real SMTP connection to the outside world.

    Paid for on 2026-07-30: once real Gmail credentials landed in .env, the
    scheduled-runner and watchdog tests' simulated disasters were EMAILED to
    the owner as live alerts, because get_settings() in a test still loads
    .env. Tests that patch smtplib.SMTP themselves are unaffected; the local
    SMTP-sink E2E uses loopback, which stays allowed.
    """
    real_smtp = smtplib.SMTP

    class LoopbackOnlySMTP(real_smtp):  # type: ignore[misc, valid-type]
        def __init__(self, host: str = "", port: int = 0, *args: object, **kwargs: object):
            if host not in _LOOPBACK_HOSTS:
                raise AssertionError(
                    f"test attempted a real SMTP connection to {host!r}; "
                    "tests must mock smtplib.SMTP or use a loopback sink"
                )
            super().__init__(host, port, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(smtplib, "SMTP", LoopbackOnlySMTP)


@pytest.fixture
def fake_claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Path to an executable wrapper around tests/fixtures/fake_claude.py.

    Behavior is controlled per-test via FAKE_CLAUDE_MODE / FAKE_CLAUDE_CAPS
    env vars (inherited by the subprocess). Capability caches are cleared
    around each use.
    """
    from app.llm.claude_capabilities import clear_capability_cache

    clear_capability_cache()
    script = FIXTURES_DIR / "fake_claude.py"
    if os.name == "nt":
        wrapper = tmp_path / "claude.cmd"
        wrapper.write_text(f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="ascii")
    else:
        wrapper = tmp_path / "claude"
        wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
        wrapper.chmod(0o755)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "success")
    monkeypatch.setenv("FAKE_CLAUDE_CAPS", "full")
    yield str(wrapper)
    clear_capability_cache()


def make_claude_settings(binary: str, **overrides: object) -> Settings:
    """Settings preconfigured for the Claude CLI provider in tests."""
    defaults: dict[str, object] = {
        "llm_provider": "claude_cli",
        "claude_binary": binary,
        "claude_timeout_seconds": 30.0,
        "claude_max_retries": 2,
        "claude_max_concurrent_processes": 1,
        "claude_articles_per_batch": 10,
        "claude_max_input_words_per_batch": 30_000,
        # The scripted/fake CLI providers answer the batch schemas only;
        # narrative composition has its own unit and mock-provider e2e
        # coverage. Digest keeps these tests' call accounting stable.
        "brief_style": "digest",
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)  # type: ignore[arg-type]


@pytest.fixture
def app_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Settings]:
    """Isolated Settings + database rooted in a temp directory."""
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setenv("OUTPUT_DIR", str(tmp_path / "briefs"))
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path / "reports"))
    monkeypatch.setenv("ALERTS_DIR", str(tmp_path / "alerts"))
    monkeypatch.setenv("TEMP_DIR", str(tmp_path / "temp"))
    monkeypatch.setenv("CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("BROWSER_PROFILE_DIR", str(tmp_path / "profile"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    # Real delivery channels must never inherit from the developer's .env —
    # the alert/e-mail tests simulate failures that would otherwise be SENT.
    monkeypatch.setenv("ENABLE_EMAIL", "false")
    monkeypatch.setenv("SMTP_HOST", "")
    monkeypatch.setenv("SMTP_USERNAME", "")
    monkeypatch.setenv("SMTP_PASSWORD", "")
    monkeypatch.setenv("EMAIL_FROM", "")
    monkeypatch.setenv("EMAIL_TO", "")
    monkeypatch.setenv("ENABLE_WEB_PUBLISH", "false")
    monkeypatch.setenv("WEB_PUBLISH_URL", "")
    monkeypatch.setenv("WEB_UPLOAD_TOKEN", "")
    get_settings.cache_clear()
    reset_engine_for_tests()
    clear_registered_secrets()
    settings = get_settings()
    init_database()
    yield settings
    get_settings.cache_clear()
    reset_engine_for_tests()
    clear_registered_secrets()
