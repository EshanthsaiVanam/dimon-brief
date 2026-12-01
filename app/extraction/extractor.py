"""Article text extraction with quality gates.

Uses trafilatura for boilerplate removal (navigation, ads, subscription boxes,
footers), preserves paragraph boundaries, and rejects results that are too
short, malformed, or dominated by navigation text. Never passes cookies,
headers, or storage anywhere — input is an HTML string only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.domain.enums import ArticleType, ExtractionStatus

MIN_BODY_WORDS = 80
MAX_NAV_LINE_RATIO = 0.4

_NAV_LINE = re.compile(
    r"(?i)^(subscribe|sign in|log in|newsletter|advertisement|read more|related articles?|"
    r"share this|follow us|more from|trending|most popular|cookie|privacy policy|terms of)"
)

_LIVE_BLOG_HINTS = re.compile(r"(?i)(live updates|live blog|liveblog|/live/)")
_VIDEO_HINTS = re.compile(r"(?i)(watch:|\bvideo\b.{0,20}player|/video/)")
_SLIDESHOW_HINTS = re.compile(r"(?i)(slideshow|photo gallery|/gallery/|in pictures)")


@dataclass
class ExtractionResult:
    status: ExtractionStatus
    body_text: str = ""
    title: str = ""
    byline: str = ""
    detected_type: ArticleType = ArticleType.REPORTING
    notes: str = ""
    paragraphs: list[str] = field(default_factory=list)


def detect_special_type(url: str, html_or_text: str) -> ArticleType | None:
    probe = f"{url}\n{html_or_text[:4000]}"
    if _LIVE_BLOG_HINTS.search(probe):
        return ArticleType.LIVE_BLOG
    if _SLIDESHOW_HINTS.search(probe):
        return ArticleType.SLIDESHOW
    if _VIDEO_HINTS.search(probe):
        return ArticleType.VIDEO
    return None


def validate_extraction(text: str) -> tuple[bool, str]:
    """Quality gate: reject suspiciously short or navigation-dominated text."""
    if not text or not text.strip():
        return False, "empty extraction"
    words = text.split()
    if len(words) < MIN_BODY_WORDS:
        return False, f"too short ({len(words)} words < {MIN_BODY_WORDS})"
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if lines:
        nav_lines = sum(1 for ln in lines if _NAV_LINE.match(ln))
        if nav_lines / len(lines) > MAX_NAV_LINE_RATIO:
            return False, "navigation-dominated extraction"
    unique_ratio = len(set(words)) / len(words)
    if unique_ratio < 0.15:
        return False, "repetitive/malformed extraction"
    return True, "ok"


def extract_article(html: str, url: str = "") -> ExtractionResult:
    """Extract article text from raw HTML with trafilatura + quality gates."""
    import trafilatura

    special = detect_special_type(url, html)

    downloaded = trafilatura.extract(
        html,
        url=url or None,
        include_comments=False,
        include_tables=False,
        favor_precision=True,
        output_format="txt",
    )
    metadata = trafilatura.extract_metadata(html, default_url=url or None)
    title = (metadata.title or "") if metadata else ""
    byline = (metadata.author or "") if metadata else ""

    if not downloaded:
        return ExtractionResult(
            status=ExtractionStatus.FAILED,
            title=title,
            byline=byline,
            detected_type=special or ArticleType.OTHER,
            notes="no article text found",
        )

    text = downloaded.strip()
    ok, reason = validate_extraction(text)
    if not ok:
        return ExtractionResult(
            status=ExtractionStatus.REJECTED,
            title=title,
            byline=byline,
            detected_type=special or ArticleType.REPORTING,
            notes=reason,
        )

    paragraphs = [p.strip() for p in text.split("\n") if p.strip()]
    return ExtractionResult(
        status=ExtractionStatus.EXTRACTED,
        body_text="\n\n".join(paragraphs),
        title=title,
        byline=byline,
        detected_type=special or ArticleType.REPORTING,
        notes="ok",
        paragraphs=paragraphs,
    )
