"""Newsletter rendering and gate-respecting brief email delivery."""

from __future__ import annotations

from unittest.mock import patch

from app.config import Settings
from app.delivery.brief_email import send_brief_newsletter
from app.delivery.newsletter import (
    coverage_status,
    newsletter_subject,
    render_newsletter_html,
    split_brief,
)

# A day when four of five papers never arrived — the shape of 2026-08-04,
# which shipped looking like a normal edition.
PARTIAL_BRIEF = """# DIMON BRIEF
## Tuesday, August 04, 2026

Estimated reading time: 13 minutes
Sources successfully processed: 1/5
Articles reviewed: 4

## Synthetic Headline

Body text.

## SOURCE HEALTH

- **Financial Times**: NOT PROCESSED — Factiva Newsstand did not look like a recognizable Newsstand page.
- **New York Post**: OK — 4 articles reviewed.
- **New York Times**: NOT PROCESSED — Factiva Newsstand did not look like a recognizable Newsstand page.
- **Washington Post**: NOT PROCESSED — Factiva Newsstand did not look like a recognizable Newsstand page.
- **Wall Street Journal**: NOT PROCESSED — Factiva Newsstand did not look like a recognizable Newsstand page.
"""

SYNTHETIC_BRIEF = """# DIMON BRIEF
## Wednesday, July 29, 2026

Estimated reading time: 2 minutes
Sources successfully processed: 5/5

## Synthetic Headline About a Synthetic Day

A synthetic first paragraph with a [link](https://example.com/story).

**A bold lead-in.** More synthetic prose.

## TAKEAWAYS

- First synthetic takeaway.
- Second synthetic takeaway.

## SOURCE HEALTH

- **Financial Times**: OK — 8 articles reviewed.
"""


class TestSplitBrief:
    def test_splits_frame_and_body(self):
        parts = split_brief(SYNTHETIC_BRIEF)
        assert parts.masthead == "DIMON BRIEF"
        assert parts.date_line == "Wednesday, July 29, 2026"
        assert parts.stats_lines == [
            "Estimated reading time: 2 minutes",
            "Sources successfully processed: 5/5",
        ]
        assert parts.body_markdown.startswith("## Synthetic Headline")
        assert "SOURCE HEALTH" in parts.body_markdown

    def test_unexpected_shape_keeps_all_text_in_body(self):
        text = "Just a paragraph with no frame at all."
        parts = split_brief(text)
        assert parts.body_markdown == text
        assert parts.date_line == ""
        assert parts.stats_lines == []

    def test_no_content_lost(self):
        """Every non-frame line of the source must survive into the body."""
        parts = split_brief(SYNTHETIC_BRIEF)
        for fragment in ("synthetic first paragraph", "Second synthetic takeaway"):
            assert fragment in parts.body_markdown


class TestCoverageStatus:
    def test_reads_partial_coverage(self):
        status = coverage_status(PARTIAL_BRIEF)
        assert (status.processed, status.total) == (1, 5)
        assert "Wall Street Journal" in status.missing
        assert "New York Post" not in status.missing
        assert status.incomplete is True

    def test_full_coverage_is_complete(self):
        status = coverage_status(SYNTHETIC_BRIEF)
        assert status.missing == ()
        assert status.incomplete is False

    def test_unparseable_brief_does_not_invent_a_warning(self):
        assert coverage_status("just some text").incomplete is False


class TestRenderNewsletter:
    def test_masthead_date_and_meta_render(self):
        html = render_newsletter_html(SYNTHETIC_BRIEF)
        assert "DIMON BRIEF" in html
        assert "Wednesday, July 29, 2026" in html
        assert "Estimated reading time: 2 minutes" in html

    def test_first_h2_is_headline_later_h2s_are_kickers(self):
        html = render_newsletter_html(SYNTHETIC_BRIEF)
        headline_pos = html.find("Synthetic Headline About a Synthetic Day")
        assert "font-size:27px" in html[html.rfind("<h2", 0, headline_pos) : headline_pos]
        takeaways_pos = html.find(">TAKEAWAYS<")
        kicker_tag = html[html.rfind("<h2", 0, takeaways_pos) : takeaways_pos]
        assert "text-transform:uppercase" in kicker_tag
        assert "border-top:2px solid" in kicker_tag

    def test_inline_styles_on_email_critical_elements(self):
        html = render_newsletter_html(SYNTHETIC_BRIEF)
        assert '<p style="' in html
        assert '<li style="' in html
        assert '<a style="' in html and 'href="https://example.com/story"' in html
        # Email clients cannot be trusted with a <style> block; nothing may
        # depend on one.
        assert "<style" not in html

    def test_draft_banner_only_when_draft(self):
        published = render_newsletter_html(SYNTHETIC_BRIEF, draft=False)
        draft = render_newsletter_html(SYNTHETIC_BRIEF, draft=True)
        assert "DRAFT — REVIEW REQUIRED" not in published
        assert "DRAFT — REVIEW REQUIRED" in draft

    def test_full_coverage_shows_no_warning(self):
        html = render_newsletter_html(SYNTHETIC_BRIEF)
        assert "INCOMPLETE EDITION" not in html

    def test_missing_sources_raise_a_visible_warning(self):
        """Regression 2026-08-04: a one-paper edition rendered on the site
        and in the inbox looking exactly like a full five-paper brief."""
        html = render_newsletter_html(PARTIAL_BRIEF)
        assert "INCOMPLETE EDITION — 1 of 5 sources available" in html
        for paper in (
            "Financial Times",
            "New York Times",
            "Washington Post",
            "Wall Street Journal",
        ):
            assert paper in html.split("Not processed today:")[1][:200]
        assert "New York Post" not in html.split("Not processed today:")[1][:200]

    def test_warning_and_draft_banners_coexist(self):
        html = render_newsletter_html(PARTIAL_BRIEF, draft=True)
        assert "DRAFT — REVIEW REQUIRED" in html
        assert "INCOMPLETE EDITION" in html

    def test_degraded_source_is_flagged_too(self):
        markdown = SYNTHETIC_BRIEF.replace(
            "- **Financial Times**: OK — 8 articles reviewed.",
            "- **Financial Times**: DEGRADED (low volume) — 2 articles reviewed.",
        )
        html = render_newsletter_html(markdown)
        assert "Thin coverage from: Financial Times" in html

    def test_subject_lines(self):
        assert newsletter_subject(SYNTHETIC_BRIEF) == "Dimon Brief — Wednesday, July 29, 2026"
        assert newsletter_subject(SYNTHETIC_BRIEF, draft=True).startswith(
            "[DRAFT — review required] "
        )


def _email_settings(**overrides) -> Settings:
    values: dict[str, object] = {
        "_env_file": None,
        "enable_email": True,
        "smtp_host": "smtp.example.com",
        "email_from": "from@example.com",
        "email_to": "to@example.com",
    }
    values.update(overrides)
    return Settings(**values)


class TestSendBriefNewsletterGates:
    def test_disabled_email_short_circuits(self):
        settings = _email_settings(enable_email=False)
        result = send_brief_newsletter("2026-07-29", settings=settings)
        assert result.sent is False
        assert "disabled" in result.reason

    def test_missing_brief_reports_cleanly(self):
        settings = _email_settings()
        with patch("app.delivery.brief_email.load_brief_markdown", return_value=None):
            result = send_brief_newsletter("2026-01-01", settings=settings)
        assert result.sent is False
        assert "no brief found" in result.reason

    def test_draft_refused_without_opt_in(self):
        settings = _email_settings()
        with (
            patch(
                "app.delivery.brief_email.load_brief_markdown",
                return_value=(SYNTHETIC_BRIEF, "DRAFT_REVIEW_REQUIRED"),
            ),
            patch("app.delivery.brief_email.send_email") as send,
        ):
            result = send_brief_newsletter("2026-07-29", settings=settings)
        assert result.sent is False
        assert "DRAFT_REVIEW_REQUIRED" in result.reason
        send.assert_not_called()

    def test_draft_sent_with_opt_in_wears_banner_and_prefix(self):
        settings = _email_settings()
        with (
            patch(
                "app.delivery.brief_email.load_brief_markdown",
                return_value=(SYNTHETIC_BRIEF, "DRAFT_REVIEW_REQUIRED"),
            ),
            patch("app.delivery.brief_email.send_email", return_value=True) as send,
        ):
            result = send_brief_newsletter("2026-07-29", allow_draft=True, settings=settings)
        assert result.sent is True
        subject, html = send.call_args.args[0], send.call_args.args[1]
        assert subject.startswith("[DRAFT — review required] ")
        assert "DRAFT — REVIEW REQUIRED" in html

    def test_published_sends_clean_newsletter(self):
        settings = _email_settings()
        with (
            patch(
                "app.delivery.brief_email.load_brief_markdown",
                return_value=(SYNTHETIC_BRIEF, "PUBLISHED"),
            ),
            patch("app.delivery.brief_email.send_email", return_value=True) as send,
        ):
            result = send_brief_newsletter("2026-07-29", settings=settings)
        assert result.sent is True
        subject, html = send.call_args.args[0], send.call_args.args[1]
        assert subject == "Dimon Brief — Wednesday, July 29, 2026"
        assert "DRAFT — REVIEW REQUIRED" not in html
