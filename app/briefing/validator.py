"""Citation validation — the gate before a brief is published.

Checks every markdown link and publication claim against the database. On any
failure the brief is marked DRAFT_REVIEW_REQUIRED, never silently published.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urlparse

from app.briefing.composer import SOURCE_DISPLAY, BriefContext
from app.normalization import normalize_url

_MD_LINK = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_AUTH_PAGE_HINTS = re.compile(
    r"(?i)(/login|/signin|/sign-in|/auth/|/subscribe\b|/account/|/paywall)"
)
_SIGNED_URL_HINTS = re.compile(r"(?i)([?&](signature|sig|token|expires|x-amz-)[^&]*)")
# Reviewer-voice annotations leaking into the brief body. A brief carrying
# one must never publish: the first live narrative brief shipped fabricated
# stories under "[editorial note:" warnings, and review #5 published six
# unreviewed clusters under a "*Editorial review note: ... could not be
# verified*" disclaimer the old two-phrase pattern missed. Matches are
# scoped to reviewer/correction voice — NOT generic journalistic hedging
# ("the claim could not be independently verified" must stay publishable),
# and NOT the degraded-mode notice ("no ... final editorial review was
# performed"), which never matches "note"/"pass"/"records" phrasings.
_UNVERIFIED_ANNOTATION = re.compile(
    r"(?i)("
    r"\[editorial note:"
    # "note" as a whole word: "the editorial notes that ..." reports on a
    # newspaper editorial and must stay publishable (2026-10-01).
    r"|editorial (?:review )?note\b"
    r"|reviewer'?s? note"
    r"|review note:"
    r"|corrections? pass"
    r"|correction cycle"
    r"|treat (?:this |it )?as unverified"
    r"|no corresponding records?"
    r"|records? (?:were |was )?not (?:supplied|provided|available)"
    r"|supplied (?:source |cluster )?records"
    r"|(?:supplied|provided) for this review"
    r"|could not be (?:verified|checked) against the"
    r")"
)
# The synthetic test collector's URL domain. Real briefs must never cite it —
# synthetic fixtures leaking into the corpus is how a fictional bank merger
# reached a PUBLISHED brief.
SYNTHETIC_URL_MARKER = "synthetic.example"


@dataclass
class ValidationReport:
    ok: bool = True
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    checked_links: int = 0

    def fail(self, message: str) -> None:
        self.ok = False
        self.errors.append(message)


def validate_brief(
    markdown: str, ctx: BriefContext, allow_synthetic: bool = False
) -> ValidationReport:
    report = ValidationReport()

    # Content the reviewer itself marked unverifiable is disqualifying, not
    # a footnote (AI-review finding on the first narrative brief).
    if _UNVERIFIED_ANNOTATION.search(markdown):
        report.fail("brief contains unverified-content annotations; cannot publish")

    known_urls: set[str] = set()
    cluster_urls: dict[str, set[str]] = {}
    for b in ctx.bundles:
        urls = {normalize_url(a.canonical_url or a.url) for a in b.cluster.articles}
        cluster_urls[b.synthesis.neutral_headline] = urls
        known_urls |= urls
    # Roundup links point at real uncovered-cluster articles; they still go
    # through every per-link check below (synthetic marker, auth page,
    # signed URL) — only the known-URL membership is granted.
    known_urls |= {normalize_url(u) for u in ctx.extra_citation_urls}

    links = _MD_LINK.findall(markdown)
    report.checked_links = len(links)
    if not links:
        report.fail("brief contains no article citations")

    # Malformed links ("https:archive.newsarticle.X" — no host, no slashes)
    # are invisible to the link regex above: they bypassed every citation
    # check in earlier briefs and read as "uncited" to the per-source gate.
    # Any such link is now itself a validation failure.
    for match in re.finditer(r"\]\((https?:(?!//)[^)\s]+)\)", markdown):
        report.fail(f"malformed citation URL (not a real link): {match.group(1)[:120]}")

    for _, url in links:
        normalized = normalize_url(url)
        if normalized not in known_urls:
            report.fail(f"citation URL not found in collected articles: {url[:120]}")
        if not allow_synthetic and SYNTHETIC_URL_MARKER in url:
            report.fail(f"citation points at synthetic test data: {url[:120]}")
        if _AUTH_PAGE_HINTS.search(urlparse(url).path):
            report.fail(f"citation points to an authentication/subscription page: {url[:120]}")
        if _SIGNED_URL_HINTS.search(url):
            report.fail(f"citation uses a temporary signed URL: {url[:120]}")

    # Substantive cluster sections must each cite at least one article.
    for b in ctx.bundles[:10]:
        headline = b.synthesis.neutral_headline
        idx = markdown.find(headline)
        if idx == -1:
            continue
        window = markdown[idx : idx + 2500]
        section_links = {normalize_url(u) for _, u in _MD_LINK.findall(window)}
        if not section_links & cluster_urls.get(headline, set()):
            report.fail(f"cluster section lacks a supporting citation: {headline[:80]}")

    # No unsupported publication claims: "Covered by:" lines may only name
    # publications whose articles are actually in that cluster.
    processed_names = {
        SOURCE_DISPLAY.get(h.source_name, h.source_name) for h in ctx.source_health if h.ok
    }
    failed_names = {
        SOURCE_DISPLAY.get(h.source_name, h.source_name) for h in ctx.source_health if not h.ok
    }
    for match in re.finditer(r"\*Covered by: ([^.]+)\.\*", markdown):
        for name in (n.strip() for n in match.group(1).split(",")):
            if name in failed_names:
                report.fail(f"brief claims coverage from a failed source: {name}")
            elif name and name not in processed_names:
                report.warnings.append(f"unrecognized publication name in coverage claim: {name}")

    # Failed sources must appear honestly in source health.
    for h in ctx.source_health:
        if not h.ok:
            display = SOURCE_DISPLAY.get(h.source_name, h.source_name)
            if f"**{display}**: NOT PROCESSED" not in markdown:
                report.fail(f"failed source not disclosed in SOURCE HEALTH: {display}")

    # The stats header and SOURCE HEALTH footer are machine-generated ground
    # truth. Run 20's correction pass obeyed a mistaken "reconcile the
    # counts" finding and rewrote them (header 35 -> 33, WaPo 2 -> 1); any
    # brief whose frame no longer matches the pipeline's own numbers fails.
    if ctx.source_health and f"Articles reviewed: {ctx.articles_reviewed}" not in markdown:
        report.fail(
            "stats header no longer matches the pipeline's article count "
            f"(expected 'Articles reviewed: {ctx.articles_reviewed}')"
        )
    from app.briefing.composer import _source_health_section

    expected_footer = _source_health_section(ctx.source_health)
    if expected_footer and expected_footer not in markdown:
        report.fail("SOURCE HEALTH footer no longer matches the machine-generated lines")

    # Every healthy source whose articles made the covered clusters must
    # survive into the FINAL text: review #7 published a brief whose FT
    # coverage — 13 articles, one covered cluster — was hollowed out to
    # zero citations by the correction pass. The slice mirrors the
    # composer's coverage cut (degraded mode passes ALL ranked clusters in
    # bundles); sources absent from covered bundles are the pipeline
    # representation gate's problem, not this check's.
    cited_urls = {normalize_url(u) for _, u in links}
    covered_bundles = ctx.bundles[: max(1, ctx.max_story_clusters)]
    for h in ctx.source_health:
        if not h.ok:
            continue
        source_urls = {
            normalize_url(a.canonical_url or a.url)
            for b in covered_bundles
            for a in b.cluster.articles
            if a.source_name == h.source_name
        }
        if source_urls and not (source_urls & cited_urls):
            display = SOURCE_DISPLAY.get(h.source_name, h.source_name)
            report.fail(f"covered source has zero citations in the final brief: {display}")

    return report
