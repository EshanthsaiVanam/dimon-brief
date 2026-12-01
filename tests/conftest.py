"""Shared test fixtures: isolated settings + fresh SQLite DB per test, and a
fake Claude Code CLI executable for provider tests (no subscription usage)."""

from __future__ import annotations

import os
import smtplib
import socket
import sys
import types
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
def pristine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Remove every app setting from the process environment.

    ``Settings(_env_file=None)`` skips .env but still reads os.environ, so a
    test asserting DEFAULTS must not inherit CI's or a developer's shell
    (CI sets LLM_PROVIDER=mock; a developer may export APP_TIMEZONE).
    """
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)


class _InMemoryKeyring(types.ModuleType):
    """Stand-in for the ``keyring`` package: a dict, empty per test."""

    def __init__(self) -> None:
        super().__init__("keyring")
        self.store: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def delete_password(self, service: str, username: str) -> None:
        self.store.pop((service, username), None)


@pytest.fixture(autouse=True)
def _isolated_keyring(monkeypatch: pytest.MonkeyPatch) -> _InMemoryKeyring:
    """No test may read or write the developer's real OS keyring.

    A test that needed stored credentials but forgot to fake them used to
    pass on a machine whose keyring held real ones (reading them into a fake
    form) and fail on CI, which has no keyring backend. Every test now starts
    with an empty in-memory keyring; tests that need credentials say so.
    """
    fake = _InMemoryKeyring()
    monkeypatch.setitem(sys.modules, "keyring", fake)
    return fake


@pytest.fixture(autouse=True)
def _no_real_claude_cli(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No test may run the developer's real Claude Code CLI (it would spend
    subscription usage and depend on a login CI never has). Settings built
    from the environment get a binary that does not exist; tests that need a
    CLI use the ``fake_claude`` fixture and pass ``claude_binary`` explicitly.
    """
    monkeypatch.setenv("CLAUDE_BINARY", str(tmp_path / "no-real-claude-in-tests"))


def _is_loopback(address: object) -> bool:
    host = address[0] if isinstance(address, tuple) and address else address
    if not isinstance(host, str):
        return True  # AF_UNIX paths and the like are local by definition
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


@pytest.fixture(autouse=True)
def _no_external_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests are hermetic: any outbound connection beyond loopback fails.

    Collectors are exercised through injected fetchers and synthetic feeds;
    a test that silently reached a real publisher would pass or fail with the
    network, not with the code.
    """
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def guarded_connect(self: socket.socket, address: object) -> None:
        if not _is_loopback(address):
            raise AssertionError(f"test attempted a real network connection to {address!r}")
        return real_connect(self, address)  # type: ignore[arg-type]

    def guarded_connect_ex(self: socket.socket, address: object) -> int:
        if not _is_loopback(address):
            raise AssertionError(f"test attempted a real network connection to {address!r}")
        return real_connect_ex(self, address)  # type: ignore[arg-type]

    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(socket.socket, "connect_ex", guarded_connect_ex)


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
