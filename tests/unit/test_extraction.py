from app.domain.enums import ArticleType, ExtractionStatus
from app.extraction import extract_article, validate_extraction
from app.extraction.extractor import detect_special_type

GOOD_PARAGRAPH = (
    "The central bank held its benchmark interest rate steady on Wednesday, citing "
    "uneven progress on inflation and a labor market that has cooled gradually. "
)

ARTICLE_HTML = f"""
<html><head>
<title>Fed Holds Rates Steady</title>
<meta name="author" content="Jane Reporter">
</head><body>
<nav><a href="/">Home</a><a href="/business">Business</a></nav>
<article>
<h1>Fed Holds Rates Steady</h1>
<p>{GOOD_PARAGRAPH}</p>
<p>{GOOD_PARAGRAPH} Officials signaled that they want several more months of data.</p>
<p>{GOOD_PARAGRAPH} Markets recovered after an initial dip in afternoon trading.</p>
<p>Economists surveyed after the meeting pushed their forecasts for the first cut
into the autumn, and several said the balance of risks has shifted. The decision
leaves borrowing costs elevated for households and businesses across the country.</p>
</article>
<footer>Subscribe to our newsletter. Privacy policy. Terms of use.</footer>
</body></html>
"""

NAV_ONLY_HTML = """
<html><body>
<nav>Home Business Markets Opinion Sports Subscribe Sign in</nav>
<div>Subscribe now! Read more. Related articles. Follow us.</div>
</body></html>
"""


class TestValidateExtraction:
    def test_accepts_good_text(self):
        text = (GOOD_PARAGRAPH * 6).strip()
        ok, reason = validate_extraction(text)
        assert ok, reason

    def test_rejects_empty(self):
        assert validate_extraction("")[0] is False

    def test_rejects_too_short(self):
        assert validate_extraction("Just a few words here.")[0] is False

    def test_rejects_navigation_dominated(self):
        nav_text = "\n".join(["Subscribe now", "Sign in", "Read more", "Trending stories"] * 30)
        ok, _reason = validate_extraction(nav_text)
        assert ok is False

    def test_rejects_repetitive(self):
        assert validate_extraction("word " * 200)[0] is False


class TestExtractArticle:
    def test_extracts_body_and_metadata(self):
        result = extract_article(ARTICLE_HTML, url="https://example.com/story")
        assert result.status == ExtractionStatus.EXTRACTED
        assert "benchmark interest rate" in result.body_text
        assert "Subscribe to our newsletter" not in result.body_text
        assert len(result.paragraphs) >= 2

    def test_rejects_navigation_page(self):
        result = extract_article(NAV_ONLY_HTML, url="https://example.com/")
        assert result.status in (ExtractionStatus.FAILED, ExtractionStatus.REJECTED)
        assert result.body_text == ""


class TestSpecialTypes:
    def test_live_blog_detected(self):
        assert (
            detect_special_type("https://example.com/live/updates-fed", "") == ArticleType.LIVE_BLOG
        )

    def test_video_detected(self):
        assert detect_special_type("https://example.com/video/clip", "") == ArticleType.VIDEO

    def test_slideshow_detected(self):
        assert (
            detect_special_type("https://example.com/gallery/photos", "") == ArticleType.SLIDESHOW
        )

    def test_regular_article_none(self):
        assert detect_special_type("https://example.com/2026/story.html", "<p>text</p>") is None
