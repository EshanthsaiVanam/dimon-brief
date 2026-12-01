"""Independent audit: model parsing and prompt construction (pure, no DB)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.quality.audit import (
    AUDIT_PROMPT,
    AUDIT_SYSTEM,
    AuditModel,
    numbered_paragraphs,
    render_audit_report,
)
from app.summarization import prompts

BRIEF = """# DIMON BRIEF
## Thursday, October 01, 2026

Estimated reading time: 15 minutes
Sources successfully processed: 2/2
Articles reviewed: 4

## A Synthetic Day

Lenders tightened terms, [Wall Street Journal](https://synthetic.example/wsj/1) reported.

Officials disputed the figures, per the [Financial Times](https://synthetic.example/ft/1).

## TAKEAWAYS

- Synthetic takeaway.

## ALSO ON THE FRONT AND BUSINESS PAGES

- [Machine line](https://synthetic.example/x)

## SOURCE HEALTH

- **Wall Street Journal**: OK — 2 articles reviewed.
"""


class TestAuditModel:
    def test_parses_a_valid_payload(self):
        audit = AuditModel.model_validate_json(
            '{"accuracy_score": 4, "attribution_score": 5, "balance_score": 3,'
            ' "problems": ["\\"tightened terms\\" — not in the WSJ record"],'
            ' "summary": "Mostly supported."}'
        )
        assert (audit.accuracy_score, audit.attribution_score, audit.balance_score) == (4, 5, 3)
        assert audit.problems and audit.summary == "Mostly supported."

    @pytest.mark.parametrize("bad", [0, 6, -1])
    def test_scores_are_bounded_one_to_five(self, bad):
        with pytest.raises(ValidationError):
            AuditModel(accuracy_score=bad, attribution_score=3, balance_score=3, summary="x")

    def test_problems_default_empty(self):
        audit = AuditModel(accuracy_score=5, attribution_score=5, balance_score=5, summary="ok")
        assert audit.problems == []
        assert audit.lowest_score == 5


class TestPrompt:
    def test_paragraphs_are_numbered_and_machine_sections_dropped(self):
        paragraphs = numbered_paragraphs(BRIEF)
        joined = "\n".join(paragraphs)
        assert paragraphs[0].startswith("[P1] ")
        assert "Lenders tightened terms" in joined
        assert "(https://synthetic.example/wsj/1)" in joined, "links kept for attribution"
        assert "SOURCE HEALTH" not in joined and "Machine line" not in joined
        assert "Articles reviewed" not in joined, "stats frame is not audited"

    def test_prompt_is_independent_of_the_editorial_reviewer(self):
        # The audit must share nothing with the pipeline's own reviewer.
        for reviewer_text in (prompts.EDITORIAL_REVIEW_SYSTEM, prompts.EDITORIAL_REVIEW_PROMPT):
            assert reviewer_text[:80] not in AUDIT_PROMPT
            assert reviewer_text[:80] not in AUDIT_SYSTEM
        for duty in ("accuracy", "attribution", "balance", "quote"):
            assert duty in AUDIT_PROMPT.lower()


class TestReport:
    def test_report_lists_scores_and_problems(self):
        audit = AuditModel(
            accuracy_score=2,
            attribution_score=4,
            balance_score=3,
            problems=['[P2] "disputed the figures" — FT record says officials confirmed them'],
            summary="One misattributed claim.",
        )
        text = render_audit_report(
            audit,
            briefing_date="2026-10-01",
            status="PUBLISHED",
            model="opus",
            stories=2,
            articles=4,
            papers=["financial_times", "wsj"],
        )
        assert text.startswith("# Independent audit")
        assert "2026-10-01" in text and "PUBLISHED" in text and "opus" in text
        assert "Accuracy: 2/5" in text and "Attribution: 4/5" in text
        assert "Balance: 3/5" in text
        assert "disputed the figures" in text
        assert "One misattributed claim." in text
