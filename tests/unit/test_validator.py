from datetime import UTC, datetime

from app.briefing.composer import BriefContext, ClusterBundle, SourceHealth, compose_brief
from app.briefing.validator import validate_brief
from app.clustering.cluster import ClusterDraft
from app.domain.enums import AuthStatus, ErrorCategory, ExtractionStatus
from app.domain.models import (
    ArticleSummaryModel,
    ClusterSynthesisModel,
    RankingSignals,
    RetrievedArticle,
)

NOW = datetime(2026, 7, 27, 8, 0, tzinfo=UTC)


def make_bundle(sources: list[str], headline: str = "A Major Development") -> ClusterBundle:
    draft = ClusterDraft()
    summaries = {}
    for i, source in enumerate(sources):
        url = f"https://{source}.example/story-{i}"
        draft.articles.append(
            RetrievedArticle(
                source_name=source,
                headline=f"{headline} ({source})",
                url=url,
                canonical_url=url,
                body_text="Body text for the story. " * 30,
                published_at=NOW,
                prominence_score=0.8,
                word_count=180,
                extraction_status=ExtractionStatus.EXTRACTED,
            )
        )
        draft.similarities[url] = 0.9
        summaries[url] = ArticleSummaryModel(
            one_sentence_summary=f"Summary of the story from {source}.",
            why_it_matters="It matters for markets.",
        )
    synthesis = ClusterSynthesisModel(
        neutral_headline=headline,
        what_happened="Something significant happened today. Officials responded quickly.",
        why_it_matters="It has broad market implications.",
        whats_new="A new development emerged.",
        publications_covering=sources,
        emphasis_differences="One outlet emphasized policy; another emphasized markets.",
    )
    return ClusterBundle(
        cluster=draft,
        synthesis=synthesis,
        signals=RankingSignals(economic_significance=0.8),
        score=5.0,
        summaries=summaries,
    )


def make_context(bundles: list[ClusterBundle], failed_source: str | None = None) -> BriefContext:
    sources = ["ny_post", "washington_post", "ny_times", "wsj", "financial_times"]
    health = [
        SourceHealth(
            source_name=s,
            ok=(s != failed_source),
            auth_status=AuthStatus.AUTH_REQUIRED
            if s == failed_source
            else AuthStatus.AUTHENTICATED,
            reviewed_count=0 if s == failed_source else 3,
            error_category=ErrorCategory.AUTH_REQUIRED if s == failed_source else None,
        )
        for s in sources
    ]
    return BriefContext(
        briefing_date=NOW, bundles=bundles, source_health=health, articles_reviewed=10
    )


class TestCitationValidation:
    def test_valid_brief_passes(self):
        ctx = make_context([make_bundle(["wsj", "ny_times"])])
        markdown, *_ = compose_brief(ctx)
        report = validate_brief(markdown, ctx)
        assert report.ok, report.errors

    def test_invented_url_fails(self):
        ctx = make_context([make_bundle(["wsj"])])
        markdown, *_ = compose_brief(ctx)
        markdown += "\n\nExtra claim. [source](https://wsj.example/invented-article)\n"
        report = validate_brief(markdown, ctx)
        assert not report.ok
        assert any("not found" in e for e in report.errors)

    def test_auth_page_citation_fails(self):
        bundle = make_bundle(["wsj"])
        bad_url = "https://wsj.example/login"
        bundle.cluster.articles[0].canonical_url = bad_url
        bundle.cluster.articles[0].url = bad_url
        ctx = make_context([bundle])
        markdown, *_ = compose_brief(ctx)
        report = validate_brief(markdown, ctx)
        assert not report.ok

    def test_signed_url_citation_fails(self):
        bundle = make_bundle(["wsj"])
        signed = "https://wsj.example/story-0?signature=abc&expires=123"
        bundle.cluster.articles[0].canonical_url = signed
        bundle.cluster.articles[0].url = signed
        ctx = make_context([bundle])
        markdown, *_ = compose_brief(ctx)
        report = validate_brief(markdown, ctx)
        assert not report.ok

    def test_covered_source_with_all_citations_stripped_fails(self):
        # Review #7: the correction pass removed every FT link after
        # composition, and the brief published with zero FT citations.
        import re

        ctx = make_context([make_bundle(["wsj", "ny_times"])])
        markdown, *_ = compose_brief(ctx)
        stripped = re.sub(r"\[[^\]]+\]\(https://wsj\.example[^)]*\)", "the Journal", markdown)
        report = validate_brief(stripped, ctx)
        assert not report.ok
        assert any("zero citations" in e for e in report.errors)

    def test_source_absent_from_covered_bundles_is_skipped(self):
        # All five sources are healthy but only two have articles in the
        # covered bundles: the others are the pipeline representation
        # gate's problem, not a validation failure.
        ctx = make_context([make_bundle(["wsj", "ny_times"])])
        markdown, *_ = compose_brief(ctx)
        report = validate_brief(markdown, ctx)
        assert report.ok, report.errors

    def test_citation_gate_respects_coverage_slice(self):
        # Degraded mode passes ALL ranked clusters in ctx.bundles; only the
        # composer's covered slice may demand citations.
        covered = make_bundle(["wsj"], headline="Covered Story")
        beyond = make_bundle(["financial_times"], headline="Uncovered Story")
        ctx = make_context([covered, beyond])
        ctx.max_story_clusters = 1
        markdown, *_ = compose_brief(ctx)
        report = validate_brief(markdown, ctx)
        assert report.ok, report.errors

    def test_correction_tampering_with_header_count_fails(self):
        # Run 20: a mistaken 'reconcile the counts' finding led the
        # correction pass to rewrite the machine-generated stats (35 -> 33).
        ctx = make_context([make_bundle(["wsj"])])
        markdown, *_ = compose_brief(ctx)
        tampered = markdown.replace(
            f"Articles reviewed: {ctx.articles_reviewed}",
            f"Articles reviewed: {ctx.articles_reviewed - 2}",
        )
        report = validate_brief(tampered, ctx)
        assert not report.ok
        assert any("stats header" in e for e in report.errors)

    def test_correction_tampering_with_footer_fails(self):
        ctx = make_context([make_bundle(["wsj"])])
        markdown, *_ = compose_brief(ctx)
        tampered = markdown.replace("OK — 3 articles reviewed", "OK — 1 articles reviewed")
        assert tampered != markdown
        report = validate_brief(tampered, ctx)
        assert not report.ok
        assert any("SOURCE HEALTH footer" in e for e in report.errors)

    def test_malformed_pseudo_link_fails_validation(self):
        # "https:archive.newsarticle.X" is invisible to the link regex — it
        # bypassed every citation check in earlier briefs. Now it fails.
        ctx = make_context([make_bundle(["wsj"])])
        markdown, *_ = compose_brief(ctx)
        markdown += "\n\nSee [Washington Post](https:archive.newsarticle.WP0001).\n"
        report = validate_brief(markdown, ctx)
        assert not report.ok
        assert any("malformed citation URL" in e for e in report.errors)

    def test_roundup_url_known_only_via_extra_citation_urls(self):
        # Roundup links cite uncovered-cluster articles: unknown without
        # ctx.extra_citation_urls, accepted with them — and still subject to
        # every per-link check.
        ctx = make_context([make_bundle(["wsj"])])
        markdown, *_ = compose_brief(ctx)
        roundup_url = "https://financial_times.example/uncovered-story"
        markdown += f"\n- **An uncovered story** — [Financial Times]({roundup_url})\n"
        assert not validate_brief(markdown, ctx).ok
        ctx.extra_citation_urls = {roundup_url}
        report = validate_brief(markdown, ctx)
        assert report.ok, report.errors

    def test_failed_source_must_be_disclosed(self):
        ctx = make_context([make_bundle(["ny_times"])], failed_source="wsj")
        markdown, *_ = compose_brief(ctx)
        report = validate_brief(markdown, ctx)
        assert report.ok, report.errors  # composer discloses it honestly
        stripped = markdown.replace(
            "**Wall Street Journal**: NOT PROCESSED", "**Wall Street Journal**: fine"
        )
        report2 = validate_brief(stripped, ctx)
        assert not report2.ok

    def test_coverage_claim_from_failed_source_fails(self):
        bundle = make_bundle(["ny_times"])
        ctx = make_context([bundle], failed_source="wsj")
        markdown, *_ = compose_brief(ctx)
        tampered = markdown.replace(
            "*Covered by: New York Times.*", "*Covered by: New York Times, Wall Street Journal.*"
        )
        report = validate_brief(tampered, ctx)
        assert not report.ok

    def test_brief_with_no_links_fails(self):
        ctx = make_context([make_bundle(["wsj"])])
        report = validate_brief("# Brief\n\nNo links at all.", ctx)
        assert not report.ok


class TestPublicationGates:
    """AI-review findings on the first narrative brief: fabricated content
    reached PUBLISHED under inline 'unverified' warnings, cited from
    synthetic test articles that had leaked into the corpus."""

    def test_unverified_annotation_blocks_publication(self):
        ctx = make_context([make_bundle(["wsj"])])
        markdown, *_ = compose_brief(ctx)
        annotated = markdown + "\n*[Editorial note: no records located. Treat as unverified.]*\n"
        report = validate_brief(annotated, ctx)
        assert not report.ok
        assert any("unverified" in e for e in report.errors)

    def _synthetic_ctx(self):
        bundle = make_bundle(["wsj"])
        for art in bundle.cluster.articles:
            art.url = "https://synthetic.example/wsj/story-1"
            art.canonical_url = art.url
        return make_context([bundle])

    def test_synthetic_citation_blocks_a_real_brief(self):
        ctx = self._synthetic_ctx()
        markdown, *_ = compose_brief(ctx)
        report = validate_brief(markdown, ctx)
        assert not report.ok
        assert any("synthetic" in e for e in report.errors)

    def test_synthetic_run_may_cite_synthetic_articles(self):
        ctx = self._synthetic_ctx()
        markdown, *_ = compose_brief(ctx)
        assert validate_brief(markdown, ctx, allow_synthetic=True).ok


class TestComposerHonesty:
    def test_adaptive_expansion_engages_below_target(self):
        from app.normalization import estimate_read_minutes

        bundles = [
            make_bundle(["wsj", "ny_times", "financial_times"], headline=f"Development {i}")
            for i in range(8)
        ]
        ctx = make_context(bundles)
        markdown, _, words, minutes = compose_brief(ctx)
        # Test prose is intentionally compact, so the composer must have
        # escalated to full expansion (per-publication detail) to add depth.
        assert "What each publication reports" in markdown
        assert words > 800
        assert minutes == estimate_read_minutes(words, ctx.words_per_minute)

    def test_opinion_labeled(self):
        from app.domain.enums import ArticleType

        bundle = make_bundle(["ny_post"])
        bundle.cluster.articles[0].article_type = ArticleType.OPINION
        ctx = make_context([bundle])
        markdown, *_ = compose_brief(ctx)
        assert "opinion" in markdown.lower()
