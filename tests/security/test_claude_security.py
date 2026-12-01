"""Security guarantees of the Claude CLI provider integration."""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.config import PROJECT_ROOT
from app.llm.base import LLMError
from app.llm.claude_cli import ClaudeCLIProvider, runtime_workspace_root
from tests.conftest import make_claude_settings

ARTICLE_BODY = "Confidential-looking article body text about the central bank decision."


class Ping(BaseModel):
    ok: bool
    word: str = ""


def _git_check_ignore(path: str) -> bool:
    result = subprocess.run(
        ["git", "check-ignore", "-q", path], cwd=PROJECT_ROOT, capture_output=True
    )
    return result.returncode == 0


class TestIgnoreRules:
    @pytest.mark.parametrize(
        "path",
        [
            "data/temp/claude-runtime/workspaces/abc123/prompt.txt",
            "data/claude-runtime/anything.txt",
            ".env",
        ],
    )
    def test_runtime_paths_git_ignored(self, path: str):
        assert _git_check_ignore(path), f"{path} must be git-ignored"

    def test_agent_settings_deny_runtime_dirs(self):
        settings = json.loads((PROJECT_ROOT / ".claude" / "settings.json").read_text())
        deny = settings["permissions"]["deny"]
        assert any("claude-runtime" in rule for rule in deny)


class TestRuntimeIsolation:
    async def test_workspace_contains_no_repository_files(self, fake_claude, tmp_path, monkeypatch):
        cwd_dump = tmp_path / "cwd.txt"
        monkeypatch.setenv("FAKE_CLAUDE_CWD_DUMP", str(cwd_dump))
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        provider = ClaudeCLIProvider(settings)
        await provider.complete_structured(Ping, "sys", "ping")
        cwd = Path(cwd_dump.read_text(encoding="utf-8"))
        assert PROJECT_ROOT not in [cwd, *cwd.parents]  # outside the source tree
        listing = list(cwd.iterdir()) if cwd.exists() else []
        assert listing == []  # empty workspace: nothing to read, nothing kept

    async def test_prompt_files_all_deleted(self, fake_claude, tmp_path):
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        provider = ClaudeCLIProvider(settings)
        for _ in range(3):
            await provider.complete_structured(Ping, "sys", f"ARTICLE TEXT: {ARTICLE_BODY}")
        root = runtime_workspace_root(settings)
        leftovers = list(root.rglob("*")) if root.exists() else []
        assert leftovers == []

    async def test_orphan_sweep(self, fake_claude, tmp_path):
        import os
        import time

        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        root = runtime_workspace_root(settings)
        stale = root / "deadbeef"
        stale.mkdir(parents=True)
        (stale / "prompt.txt").write_text("orphaned prompt content")
        old = time.time() - 48 * 3600
        os.utime(stale, (old, old))
        ClaudeCLIProvider(settings)  # init sweeps orphans
        assert not stale.exists()


class TestNoLeaks:
    async def test_article_text_never_in_argv(self, fake_claude, tmp_path, monkeypatch):
        args_dump = tmp_path / "args.json"
        monkeypatch.setenv("FAKE_CLAUDE_ARGS_DUMP", str(args_dump))
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        provider = ClaudeCLIProvider(settings)
        await provider.complete_structured(Ping, "sys", f"ARTICLE TEXT:\n{ARTICLE_BODY}")
        argv = json.loads(args_dump.read_text(encoding="utf-8"))
        assert ARTICLE_BODY not in " ".join(argv)

    async def test_prompts_never_logged(self, fake_claude, tmp_path, caplog):
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        provider = ClaudeCLIProvider(settings)
        with caplog.at_level(logging.DEBUG):
            await provider.complete_structured(Ping, "sys", f"ARTICLE TEXT: {ARTICLE_BODY}")
        assert ARTICLE_BODY not in caplog.text

    async def test_stderr_secrets_never_in_exception_or_logs(
        self, fake_claude, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "secret_stderr")
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        provider = ClaudeCLIProvider(settings)
        with caplog.at_level(logging.DEBUG), pytest.raises(LLMError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping", max_attempts=1)
        leaked = "sk-ant-fake1234567890abcdefghij"
        assert leaked not in str(exc_info.value)
        assert leaked not in repr(exc_info.value.__cause__ or "")
        assert leaked not in caplog.text

    async def test_auth_identity_never_retained(self, fake_claude):
        """`claude auth status` output contains an email on purpose; the app
        must keep only logged_in + subscription_type."""
        from app.llm.claude_capabilities import get_auth_status

        status = await get_auth_status(fake_claude)
        assert "should-never-appear" not in status.model_dump_json()

    def test_dashboard_claude_block_shows_no_identity(self, app_settings, fake_claude, monkeypatch):
        from app.api.server import _claude_status_display
        from app.llm.claude_capabilities import clear_capability_cache

        clear_capability_cache()
        settings = make_claude_settings(fake_claude)
        display = _claude_status_display(settings)
        blob = json.dumps({k: str(v) for k, v in display.items()})
        assert "should-never-appear" not in blob
        assert "org-" not in blob
        assert "logged in (max" in blob
        clear_capability_cache()

    def test_no_claude_credential_env_vars_in_example(self):
        example = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
        for forbidden in (
            "CLAUDE_EMAIL",
            "CLAUDE_PASSWORD",
            "CLAUDE_TOKEN",
            "CLAUDE_OAUTH",
            "CLAUDE_COOKIE",
            "CLAUDE_SESSION",
        ):
            assert forbidden not in example
