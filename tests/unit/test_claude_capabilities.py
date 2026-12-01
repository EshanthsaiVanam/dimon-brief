import pytest

from app.llm.claude_capabilities import (
    clear_capability_cache,
    detect_capabilities,
    get_auth_status,
    resolve_claude_binary,
)
from app.llm.claude_errors import ClaudeCLIError, ClaudeErrorCategory


class TestBinaryResolution:
    def test_missing_binary_raises_not_installed(self):
        with pytest.raises(ClaudeCLIError) as exc_info:
            resolve_claude_binary("definitely-not-a-real-binary-xyz")
        assert exc_info.value.category == ClaudeErrorCategory.CLAUDE_NOT_INSTALLED

    def test_fake_binary_resolves(self, fake_claude):
        assert resolve_claude_binary(fake_claude)


class TestCapabilityDetection:
    async def test_full_capabilities(self, fake_claude):
        caps = await detect_capabilities(fake_claude)
        assert caps.version.startswith("2.1")
        assert caps.supports_print_mode
        assert caps.supports_json_output
        assert caps.supports_json_schema
        assert caps.supports_no_session_persistence
        assert caps.supports_model_selection
        assert caps.supports_tool_restrictions
        assert caps.supports_system_prompt
        assert caps.supports_auth_status
        assert caps.usable

    async def test_no_schema_capability_set(self, fake_claude, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_CAPS", "no_schema")
        clear_capability_cache()
        caps = await detect_capabilities(fake_claude)
        assert caps.usable
        assert not caps.supports_json_schema  # falls back to prompt-embedded schema

    async def test_old_cli_not_usable(self, fake_claude, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_CAPS", "old")
        clear_capability_cache()
        caps = await detect_capabilities(fake_claude)
        assert not caps.supports_print_mode
        assert not caps.usable

    async def test_detection_cached_per_process(self, fake_claude):
        caps1 = await detect_capabilities(fake_claude)
        caps2 = await detect_capabilities(fake_claude)
        assert caps1 is caps2


class TestAuthStatusSanitization:
    async def test_only_sanitized_fields_retained(self, fake_claude):
        """The fake emits an email/orgId on purpose; the app must never keep them."""
        status = await get_auth_status(fake_claude)
        assert status.available
        assert status.logged_in
        assert status.subscription_type == "max"
        dumped = status.model_dump_json()
        assert "should-never-appear" not in dumped
        assert "email" not in dumped
        assert "org" not in dumped.lower()

    async def test_logged_out(self, fake_claude, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "logged_out")
        clear_capability_cache()
        status = await get_auth_status(fake_claude)
        assert status.available
        assert not status.logged_in
