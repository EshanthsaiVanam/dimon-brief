from app.llm.claude_capabilities import clear_capability_cache
from app.llm.claude_doctor import claude_doctor_report
from tests.conftest import make_claude_settings


class TestClaudeDoctor:
    async def test_healthy_report_with_live_test(self, fake_claude, tmp_path):
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        lines, problems = await claude_doctor_report(settings, run_live_test=True)
        text = "\n".join(lines)
        assert problems == 0
        assert "Claude Code installed: Yes" in text
        assert "logged in (max subscription)" in text
        assert "Test invocation: Successful" in text
        assert "Runtime working directory isolated: Yes" in text
        assert "API fallback enabled: No" in text
        # Identity data from `auth status` must never surface.
        assert "should-never-appear" not in text
        assert "org-" not in text

    async def test_skip_live_test(self, fake_claude, tmp_path):
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        lines, problems = await claude_doctor_report(settings, run_live_test=False)
        assert problems == 0
        assert any("skipped" in line for line in lines)
        assert not any("Successful" in line for line in lines)

    async def test_not_installed(self, tmp_path):
        clear_capability_cache()
        settings = make_claude_settings("no-such-binary-qqq", temp_dir=str(tmp_path / "rt"))
        lines, problems = await claude_doctor_report(settings, run_live_test=False)
        assert problems == 1
        assert any("installed: No" in line for line in lines)
        clear_capability_cache()

    async def test_not_logged_in_flagged(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_MODE", "logged_out")
        clear_capability_cache()
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        lines, problems = await claude_doctor_report(settings, run_live_test=False)
        assert problems >= 1
        assert any("NOT logged in" in line for line in lines)

    async def test_old_cli_flagged(self, fake_claude, tmp_path, monkeypatch):
        monkeypatch.setenv("FAKE_CLAUDE_CAPS", "old")
        clear_capability_cache()
        settings = make_claude_settings(fake_claude, temp_dir=str(tmp_path / "rt"))
        lines, problems = await claude_doctor_report(settings, run_live_test=False)
        assert problems >= 1
        assert any("too old" in line for line in lines)
