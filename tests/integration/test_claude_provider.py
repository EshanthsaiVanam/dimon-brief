"""ClaudeCLIProvider behavior through the fake Claude executable."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from app.llm.base import LLMError
from app.llm.claude_cli import ClaudeCLIProvider, runtime_workspace_root
from app.llm.claude_errors import ClaudeCLIError, ClaudeErrorCategory
from tests.conftest import make_claude_settings

ARTICLE_TEXT = "The central bank held rates steady while markets watched closely."


class Ping(BaseModel):
    ok: bool
    word: str = ""


def make_provider(fake_claude: str, tmp_path: Path, **overrides) -> ClaudeCLIProvider:
    overrides.setdefault("temp_dir", str(tmp_path / "runtime-temp"))
    return ClaudeCLIProvider(make_claude_settings(fake_claude, **overrides))


class TestInvocation:
    async def test_successful_structured_call(self, fake_claude, tmp_path):
        provider = make_provider(fake_claude, tmp_path)
        result = await provider.complete_structured(Ping, "system", "ping please")
        assert result.ok is True
        assert result.word == "ready"
        # Official token counts from the envelope — never fabricated.
        assert provider.tracker.usage.input_tokens == 120
        assert provider.tracker.usage.output_tokens == 60
        assert provider.tracker.billing_type == "subscription_cli"
        assert provider.tracker.summary()["approx_cost_usd"] == 0.0

    async def test_prompt_travels_via_stdin_not_argv(self, fake_claude, tmp_path, monkeypatch):
        args_dump = tmp_path / "args.json"
        stdin_dump = tmp_path / "stdin.txt"
        monkeypatch.setenv("FAKE_CLAUDE_ARGS_DUMP", str(args_dump))
        monkeypatch.setenv("FAKE_CLAUDE_STDIN_DUMP", str(stdin_dump))
        provider = make_provider(fake_claude, tmp_path)
        prompt = f"ARTICLE TEXT:\n{ARTICLE_TEXT}"
        await provider.complete_structured(Ping, "system instructions", prompt)
        argv = json.loads(args_dump.read_text(encoding="utf-8"))
        assert ARTICLE_TEXT not in " ".join(argv)  # never in process listing
        assert ARTICLE_TEXT in stdin_dump.read_text(encoding="utf-8")

    async def test_isolated_workspace_used_and_cleaned(self, fake_claude, tmp_path, monkeypatch):
        cwd_dump = tmp_path / "cwd.txt"
        monkeypatch.setenv("FAKE_CLAUDE_CWD_DUMP", str(cwd_dump))
        provider = make_provider(fake_claude, tmp_path)
        await provider.complete_structured(Ping, "sys", "ping")
        cwd = Path(cwd_dump.read_text(encoding="utf-8"))
        root = runtime_workspace_root(provider.settings)
        assert root in cwd.parents  # ran inside the runtime workspace area
        for marker in (".git", "app", ".env", "CLAUDE.md", "AGENTS.md"):
            assert not (cwd / marker).exists()
        assert not cwd.exists()  # workspace deleted in finally
        assert list(root.iterdir()) == []  # nothing left behind

    async def test_api_keys_stripped_from_child_env(self, fake_claude, tmp_path, monkeypatch):
        env_dump = tmp_path / "env.json"
        monkeypatch.setenv("FAKE_CLAUDE_ENV_DUMP", str(env_dump))
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-be-stripped")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-should-be-stripped")
        provider = make_provider(fake_claude, tmp_path)
        await provider.complete_structured(Ping, "sys", "ping")
        seen = json.loads(env_dump.read_text(encoding="utf-8"))
        assert seen == {"ANTHROPIC_API_KEY": False, "OPENAI_API_KEY": False}

    async def test_command_flags(self, fake_claude, tmp_path, monkeypatch):
        import os

        args_dump = tmp_path / "args.json"
        stdin_dump = tmp_path / "stdin.txt"
        monkeypatch.setenv("FAKE_CLAUDE_ARGS_DUMP", str(args_dump))
        monkeypatch.setenv("FAKE_CLAUDE_STDIN_DUMP", str(stdin_dump))
        provider = make_provider(fake_claude, tmp_path, claude_model="claude-sonnet-5")
        await provider.complete_structured(Ping, "sys", "ping")
        argv = json.loads(args_dump.read_text(encoding="utf-8"))
        assert "--print" in argv
        assert "--output-format" in argv and "json" in argv
        assert "--no-session-persistence" in argv
        assert "--disallowedTools" in argv  # agent tools disabled
        assert any("Bash" in a and "Edit" in a for a in argv)
        assert "--model" in argv and "claude-sonnet-5" in argv
        assert "--dangerously-skip-permissions" not in argv
        assert "--bare" not in argv  # would break subscription auth
        stdin_text = stdin_dump.read_text(encoding="utf-8")
        if os.name == "nt":
            # .cmd shim transport: complex strings must NOT be in argv —
            # cmd.exe would mangle quotes/newlines. They travel via stdin.
            assert "--json-schema" not in argv
            assert "--system-prompt" not in argv
            assert "Schema:" in stdin_text  # schema embedded in stdin payload
        else:
            assert "--json-schema" in argv

    async def test_no_multiline_or_json_argv_through_cmd_shim(
        self, fake_claude, tmp_path, monkeypatch
    ):
        """No argv element may contain newlines or JSON braces on shim transport."""
        import os

        if os.name != "nt":
            pytest.skip("cmd shim transport is Windows-specific")
        args_dump = tmp_path / "args.json"
        monkeypatch.setenv("FAKE_CLAUDE_ARGS_DUMP", str(args_dump))
        provider = make_provider(fake_claude, tmp_path)
        await provider.complete_structured(Ping, "sys with\nnewlines", "ping")
        argv = json.loads(args_dump.read_text(encoding="utf-8"))
        for arg in argv:
            assert "\n" not in arg
            assert "{" not in arg

    async def test_prose_wrapped_json_still_parses(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "prose_wrapped")
        provider = make_provider(fake_claude, tmp_path)
        result = await provider.complete_structured(Ping, "sys", "ping")
        assert result.ok is True

    async def test_oversized_output_bounded(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "huge_output")
        provider = make_provider(fake_claude, tmp_path)
        with pytest.raises(LLMError):
            await provider.complete_structured(Ping, "sys", "ping", max_attempts=1)


class TestFailureBehavior:
    async def test_malformed_json_retries_then_fails(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "malformed_json")
        provider = make_provider(fake_claude, tmp_path)
        with pytest.raises(LLMError):
            await provider.complete_structured(Ping, "sys", "ping", max_attempts=2)

    async def test_auth_error_fails_fast_no_retries(self, fake_claude, tmp_path, monkeypatch):
        counter_dir = tmp_path / "calls"
        counter_dir.mkdir()
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "auth_error")
        monkeypatch.setenv("FAKE_CLAUDE_ARGS_DUMP", str(counter_dir / "args.json"))
        provider = make_provider(fake_claude, tmp_path)
        with pytest.raises(ClaudeCLIError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping", max_attempts=3)
        assert exc_info.value.category == ClaudeErrorCategory.CLAUDE_AUTH_REQUIRED
        assert exc_info.value.provider_unavailable

    async def test_usage_limit_classified(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "usage_limit")
        provider = make_provider(fake_claude, tmp_path)
        with pytest.raises(ClaudeCLIError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping")
        assert exc_info.value.category == ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED

    async def test_secret_shaped_stderr_sanitized(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "secret_stderr")
        provider = make_provider(fake_claude, tmp_path)
        with pytest.raises(LLMError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping", max_attempts=1)
        assert "sk-ant-fake1234567890abcdefghij" not in str(
            exc_info.value
        )  # pragma: allowlist secret

    async def test_timeout_kills_process_and_cleans_workspace(
        self, fake_claude, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "timeout")
        provider = make_provider(fake_claude, tmp_path, claude_timeout_seconds=2.0)
        with pytest.raises(LLMError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping", max_attempts=1)
        # Timeout is retryable, so with attempts exhausted the base wraps it;
        # the classified cause must be CLAUDE_TIMEOUT.
        cause = exc_info.value.__cause__
        assert isinstance(cause, ClaudeCLIError)
        assert cause.category == ClaudeErrorCategory.CLAUDE_TIMEOUT
        root = runtime_workspace_root(provider.settings)
        assert not root.exists() or list(root.iterdir()) == []

    async def test_transient_failure_then_success_retries(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "fail_once")
        monkeypatch.setenv("FAKE_CLAUDE_COUNTER_FILE", str(tmp_path / "counter"))
        provider = make_provider(fake_claude, tmp_path)
        result = await provider.complete_structured(Ping, "sys", "ping", max_attempts=3)
        assert result.ok is True

    async def test_old_cli_refused_before_invocation(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_CAPS", "old")
        from app.llm.claude_capabilities import clear_capability_cache

        clear_capability_cache()
        provider = make_provider(fake_claude, tmp_path)
        with pytest.raises(ClaudeCLIError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping")
        assert exc_info.value.category == ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED

    async def test_no_tool_restriction_refused(self, fake_claude, tmp_path, monkeypatch):
        """A CLI that cannot disable tools must never run runtime prompts."""
        monkeypatch.setenv("FAKE_CLAUDE_CAPS", "no_tools")
        from app.llm.claude_capabilities import clear_capability_cache

        clear_capability_cache()
        provider = make_provider(fake_claude, tmp_path)
        with pytest.raises(ClaudeCLIError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping")
        assert exc_info.value.category == ClaudeErrorCategory.CLAUDE_CAPABILITY_UNSUPPORTED

    async def test_missing_executable(self, tmp_path):
        from app.llm.claude_capabilities import clear_capability_cache

        clear_capability_cache()
        provider = make_provider("no-such-claude-binary-abc", tmp_path)
        with pytest.raises(ClaudeCLIError) as exc_info:
            await provider.complete_structured(Ping, "sys", "ping")
        assert exc_info.value.category == ClaudeErrorCategory.CLAUDE_NOT_INSTALLED
        clear_capability_cache()


class TestSchemaFallback:
    async def test_no_native_schema_uses_prompt_fallback(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_CAPS", "no_schema")
        from app.llm.claude_capabilities import clear_capability_cache

        clear_capability_cache()
        args_dump = tmp_path / "args.json"
        monkeypatch.setenv("FAKE_CLAUDE_ARGS_DUMP", str(args_dump))
        provider = make_provider(fake_claude, tmp_path)
        result = await provider.complete_structured(Ping, "sys", "ping")
        assert result.ok is True
        argv = json.loads(args_dump.read_text(encoding="utf-8"))
        assert "--json-schema" not in argv  # not passed when unsupported

    async def test_structured_output_validated_by_pydantic(self, fake_claude, tmp_path):
        provider = make_provider(fake_claude, tmp_path)
        result = await provider.complete_structured(Ping, "sys", "ping")
        assert isinstance(result, Ping)
        assert result.word == "ready"
