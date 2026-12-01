"""Run-report rendering: the paper trail that keeps reviewer findings out of
the published brief and makes coverage decisions auditable (review #5)."""

from __future__ import annotations

from pathlib import Path

from app.briefing.review import ReviewOutcome
from app.briefing.run_report import render_run_report, write_run_report
from app.briefing.validator import ValidationReport
from app.clustering.cluster import ClusterDraft
from app.domain.enums import AuthStatus, ErrorCategory
from app.domain.models import (
    EditorialReviewModel,
    RankingSignals,
    RetrievedArticle,
    SourceResult,
)


def _cluster(title: str, sources: list[str]) -> ClusterDraft:
    return ClusterDraft(
        articles=[
            RetrievedArticle(
                source_name=s,
                headline=title,
                url=f"https://{s}.example/{i}",
                prominence_score=0.9,
            )
            for i, s in enumerate(sources)
        ]
    )


def _ranked():
    return [
        (_cluster("Fed decision looms", ["wsj", "ny_times"]), RankingSignals(), 4.2),
        (
            _cluster("Sports obituary filler", ["ny_post"]),
            RankingSignals(off_topic_penalty=0.33),
            1.1,
        ),
    ]


def _results():
    return [
        SourceResult(source_name="wsj", ok=True, auth_status=AuthStatus.AUTHENTICATED),
        SourceResult(
            source_name="financial_times",
            ok=False,
            auth_status=AuthStatus.AUTH_REQUIRED,
            error_category=ErrorCategory.AUTH_REQUIRED,
            safe_error_message="requires reauthentication",
        ),
    ]


def _review():
    return ReviewOutcome(
        markdown="x",
        findings=EditorialReviewModel(
            publishable=False,
            required_corrections=["Fix the SpaceX number role."],
            unsupported_claims=["Valuation stated as raised amount."],
            clusters_checked=["R1"],
        ),
        corrected=False,
        publishable=False,
        skipped_reason="review did not confirm 1 cluster(s)",
        unchecked_clusters=["R2: Sports obituary filler"],
    )


class TestRenderRunReport:
    def _render(self, **overrides):
        kwargs = {
            "briefing_date": "2026-07-28",
            "status": "draft_review_required",
            "words": 3500,
            "read_minutes": 18,
            "articles_reviewed": 45,
            "results": _results(),
            "ranked": _ranked(),
            "covered": [0],
            "review": _review(),
            "validation": ValidationReport(),
            "publish_blockers": ["ft: only 1 article(s) extracted from a healthy source"],
        }
        kwargs.update(overrides)
        return render_run_report(**kwargs)

    def test_reviewer_findings_recorded_in_report(self):
        text = self._render()
        assert "Fix the SpaceX number role." in text
        assert "Valuation stated as raised amount." in text
        assert "UNCONFIRMED cluster: R2: Sports obituary filler" in text
        assert "review did not confirm 1 cluster(s)" in text

    def test_ranking_marks_coverage_and_flags(self):
        text = self._render()
        assert "COVERED" in text
        assert "Fed decision looms" in text
        assert "off-topic 0.33" in text
        assert "Sports obituary filler" in text

    def test_gates_and_sources_disclosed(self):
        text = self._render()
        assert "BLOCKED: ft: only 1 article(s)" in text
        assert "**financial_times**: FAILED (AUTH_REQUIRED)" in text
        assert "**wsj**: OK" in text

    def test_reviewed_and_collected_counts_both_labeled(self):
        # Review #7: 44 vs 71 — the same word covered two pipeline stages.
        text = self._render(corpus_counts={"wsj": 4, "financial_times": 0})
        assert "**wsj**: OK, 4 reviewed (0 collected)" in text

    def test_collected_only_when_no_corpus_counts(self):
        text = self._render()
        assert "0 collected" in text
        assert "reviewed (" not in text

    def test_factiva_editions_rendered(self):
        text = self._render(
            factiva={
                "editions": [
                    {
                        "display_name": "Wall Street Journal",
                        "edition_date": "2026-07-28",
                        "section_counts": {"Front Page": 9, "Business & Finance": 12},
                        "listings_collected": 40,
                        "listings_after_dedupe": 33,
                        "articles_selected": 12,
                        "articles_extracted": 12,
                        "sample_headlines": ["A front page headline"],
                        "excluded_samples": ["Skipped story — excluded by triage"],
                    }
                ]
            }
        )
        assert "### Wall Street Journal" in text
        assert "Front Page=9" in text
        assert "x Skipped story — excluded by triage" in text

    def test_review_not_run_disclosed(self):
        text = self._render(review=None)
        assert "Not run (disabled or degraded mode)." in text


class TestWriteRunReport:
    def test_writes_file(self, tmp_path: Path):
        path = tmp_path / "reports" / "dimon-run-2026-07-28.md"
        assert write_run_report(path, "# Run report")
        assert path.read_text(encoding="utf-8") == "# Run report"

    def test_failure_is_nonfatal(self, tmp_path: Path):
        blocked = tmp_path / "not-a-dir"
        blocked.write_text("file, not dir", encoding="utf-8")
        assert not write_run_report(blocked / "x.md", "content")


class TestSignInPathVisibility:
    """2026-08-23/24: a lapsed Factiva session failed the same way for days and
    the report never showed which sign-in step it died on. The trace now
    reaches the report whether recovery SUCCEEDED or failed."""

    def _render(self, factiva):
        return render_run_report(
            briefing_date="2026-08-24",
            status="published",
            words=3800,
            read_minutes=17,
            articles_reviewed=44,
            results=[
                SourceResult(source_name="wsj", ok=True, auth_status=AuthStatus.AUTHENTICATED)
            ],
            ranked=[],
            covered=[],
            review=None,
            validation=ValidationReport(),
            publish_blockers=[],
            factiva=factiva,
        )

    def test_successful_recovery_path_is_shown(self):
        text = self._render(
            {
                "editions": [{"publication_key": "wsj", "display_name": "WSJ"}],
                "auth_trace": [
                    "entry-url-opened",
                    "ut-sso-form-detected",
                    "ut-sso-credentials-submitted",
                    "duo-in-progress",
                    "factiva-reached",
                    "newsstand-restored",
                ],
            }
        )
        assert "Sign-in path:" in text
        # The order is the diagnosis: the library link must lead.
        assert "entry-url-opened -> ut-sso-form-detected" in text
        assert "duo-in-progress" in text
        assert "newsstand-restored" in text

    def test_no_line_when_no_recovery_was_needed(self):
        """A healthy session says nothing — the line is a signal, not noise."""
        text = self._render(
            {"editions": [{"publication_key": "wsj", "display_name": "WSJ"}], "auth_trace": []}
        )
        assert "Sign-in path:" not in text
