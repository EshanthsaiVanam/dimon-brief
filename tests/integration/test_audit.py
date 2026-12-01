"""Weekly independent audit over a stored brief (synthetic data only)."""

from __future__ import annotations

import argparse
import asyncio
import json

import pytest
from sqlalchemy import func, select

from app.database import models as db
from app.database.engine import session_scope
from app.llm.base import LLMProvider, TokenUsage
from app.llm.mock import MockProvider
from app.pipeline import run_daily
from app.quality.audit import AuditError, run_audit


class AuditProvider(LLMProvider):
    """Answers the audit schema with a canned payload; records every call."""

    name = "scripted"
    model = "scripted-default"

    def __init__(self, payload: dict | None = None) -> None:
        super().__init__(max_concurrency=1, timeout_seconds=5.0)
        self.payload = payload or {
            "accuracy_score": 4,
            "attribution_score": 2,
            "balance_score": 5,
            "problems": ['[P3] "tightened terms" — no record says so'],
            "summary": "One unsupported claim; attribution slips twice.",
        }
        self.prompts: list[str] = []
        self.models: list[str | None] = []

    def model_for(self, task: str) -> str:
        return {"brief_composition": "opus", "editorial_review": "sonnet"}.get(task, self.model)

    async def _complete_text(self, system, prompt, max_tokens, schema_json=None, model=None):
        assert schema_json and "accuracy_score" in schema_json
        self.prompts.append(prompt)
        self.models.append(model)
        return json.dumps(self.payload), TokenUsage(1, 1)


async def _seed(app_settings) -> str:
    outcome = await run_daily(synthetic=True, settings=app_settings, provider=MockProvider())
    with session_scope() as session:
        brief = session.get(db.Briefing, outcome.briefing_id)
        assert brief is not None and brief.status.startswith("PUBLISHED")
        return brief.briefing_date


def _brief_count() -> int:
    with session_scope() as session:
        return session.scalar(select(func.count()).select_from(db.Briefing)) or 0


class TestRunAudit:
    async def test_audits_latest_published_brief_and_saves_report(self, app_settings):
        day = await _seed(app_settings)
        provider = AuditProvider()
        before = _brief_count()

        result = await run_audit(app_settings, provider)

        assert result.briefing_date == day
        assert result.path == app_settings.resolve(app_settings.reports_dir) / f"audit-{day}.md"
        text = result.path.read_text(encoding="utf-8")
        assert "Attribution: 2/5" in text and "tightened terms" in text
        assert result.audit.lowest_score == 2
        # One call, on the editorial-review model: it differs from the
        # writer's (opus), so the auditor does not share the writer's blind spots.
        assert len(provider.prompts) == 1 and provider.models == ["sonnet"]
        assert result.model == "sonnet"
        prompt = provider.prompts[0]
        assert "[P1]" in prompt and "SOURCE MATERIAL" in prompt
        assert "https://synthetic.example/" in prompt, "headlines + links of the record"
        assert _brief_count() == before, "the audit never writes brief rows"
        assert result.emailed is False

    async def test_explicit_model_override(self, app_settings):
        await _seed(app_settings)
        provider = AuditProvider()
        await run_audit(app_settings, provider, model="opus")
        assert provider.models == ["opus"]

    async def test_same_model_for_writer_and_reviewer_keeps_it(self, app_settings):
        class OneModel(AuditProvider):
            def model_for(self, task: str) -> str:
                return "opus"

        await _seed(app_settings)
        provider = OneModel()
        result = await run_audit(app_settings, provider)
        assert provider.models == ["opus"] and result.model == "opus"

    async def test_report_states_what_it_audits_against(self, app_settings):
        await _seed(app_settings)
        result = await run_audit(app_settings, AuditProvider())
        text = result.path.read_text(encoding="utf-8")
        assert "## Scope" in text
        assert "not the article text" in text
        assert "cannot catch" in text and "synthesis" in text

    async def test_drafts_are_not_picked_as_latest(self, app_settings):
        day = await _seed(app_settings)
        with session_scope() as session:
            for brief in session.scalars(select(db.Briefing)):
                brief.status = "DRAFT_REVIEW_REQUIRED"
        with pytest.raises(AuditError, match="no published brief"):
            await run_audit(app_settings, AuditProvider())
        # An explicit --date still audits it (the status is shown).
        result = await run_audit(app_settings, AuditProvider(), briefing_date=day)
        assert "DRAFT_REVIEW_REQUIRED" in result.path.read_text(encoding="utf-8")

    async def test_unknown_date_is_an_error(self, app_settings):
        await _seed(app_settings)
        with pytest.raises(AuditError, match="no brief"):
            await run_audit(app_settings, AuditProvider(), briefing_date="1999-01-01")

    async def test_email_is_not_sent_when_disabled(self, app_settings, monkeypatch):
        sent: list[tuple[str, str]] = []
        monkeypatch.setattr(
            "app.delivery.email.send_email",
            lambda subject, body, settings=None, **_: sent.append((subject, body)) or True,
        )
        await _seed(app_settings)
        result = await run_audit(app_settings, AuditProvider())
        assert sent == [] and result.emailed is False

    async def test_email_summary_sent_when_enabled(self, app_settings, monkeypatch):
        sent: list[tuple[str, str]] = []
        monkeypatch.setattr(
            "app.delivery.email.send_email",
            lambda subject, body, settings=None, **_: sent.append((subject, body)) or True,
        )
        day = await _seed(app_settings)
        enabled = app_settings.model_copy(update={"enable_email": True})
        result = await run_audit(
            enabled,
            AuditProvider(
                {
                    "accuracy_score": 3,
                    "attribution_score": 4,
                    "balance_score": 4,
                    "problems": ['<script>"x"</script> problem'],
                    "summary": "Fine & dandy.",
                }
            ),
        )
        assert result.emailed is True
        [(subject, body)] = sent
        assert day in subject and "accuracy 3/5" in subject
        assert "Fine &amp; dandy." in body and "<script>" not in body, "escaped"

    async def test_email_exception_never_loses_the_report(self, app_settings, monkeypatch):
        def explode(*args, **kwargs):
            raise RuntimeError("smtp misconfigured")

        monkeypatch.setattr("app.delivery.email.send_email", explode)
        await _seed(app_settings)
        enabled = app_settings.model_copy(update={"enable_email": True})
        result = await run_audit(enabled, AuditProvider())
        assert result.emailed is False and result.path.exists()

    async def test_provider_failure_raises_and_writes_nothing(self, app_settings):
        await _seed(app_settings)

        class Down(AuditProvider):
            async def _complete_text(self, *args, **kwargs):
                raise _NotRetryable("down")

        with pytest.raises(AuditError, match="audit call failed"):
            await run_audit(app_settings, Down())
        reports = app_settings.resolve(app_settings.reports_dir)
        assert not list(reports.glob("audit-*.md"))


class _NotRetryable(RuntimeError):
    retryable = False


class TestCli:
    def test_parser_registers_audit_brief(self, app_settings):
        from app.cli import build_parser

        args = build_parser().parse_args(["audit-brief", "--latest"])
        assert args.latest is True and args.date is None and args.mock is False
        args = build_parser().parse_args(["audit-brief", "--date", "2026-10-01", "--mock"])
        assert args.date == "2026-10-01" and args.mock is True
        with pytest.raises(SystemExit):
            build_parser().parse_args(["audit-brief", "--latest", "--date", "2026-10-01"])

    def test_cli_mock_audit(self, app_settings, capsys):
        from app.cli import cmd_audit_brief

        day = asyncio.run(_seed(app_settings))
        code = cmd_audit_brief(argparse.Namespace(latest=True, date=None, mock=True, model=None))
        out = capsys.readouterr().out
        assert code in (0, 2)
        assert f"audit-{day}.md" in out

    def test_cli_nothing_to_audit(self, app_settings, capsys):
        from app.cli import cmd_audit_brief

        code = cmd_audit_brief(argparse.Namespace(latest=True, date=None, mock=True, model=None))
        assert code == 1
        assert "no published brief" in capsys.readouterr().out
