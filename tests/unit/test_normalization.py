from app.normalization import (
    content_hash,
    estimate_read_minutes,
    normalize_headline,
    normalize_url,
    word_count,
)


class TestNormalizeUrl:
    def test_strips_tracking_params(self):
        url = "https://www.example.com/story?utm_source=x&utm_campaign=y&id=7"
        assert normalize_url(url) == "https://example.com/story?id=7"

    def test_strips_www_and_mobile_prefixes(self):
        assert normalize_url("http://www.example.com/a/") == "https://example.com/a"
        assert normalize_url("https://m.example.com/a") == "https://example.com/a"
        assert normalize_url("https://amp.example.com/a/amp/") == "https://example.com/a"

    def test_removes_fragment_and_sorts_query(self):
        assert (
            normalize_url("https://example.com/x?b=2&a=1#section")
            == "https://example.com/x?a=1&b=2"
        )

    def test_equivalent_urls_normalize_identically(self):
        a = normalize_url("https://www.nytimes.com/2026/07/27/business/fed.html?smid=tw-share")
        b = normalize_url("https://nytimes.com/2026/07/27/business/fed.html")
        assert a == b

    def test_empty(self):
        assert normalize_url("") == ""
        assert normalize_url("   ") == ""


class TestNormalizeHeadline:
    def test_lowercases_and_removes_stopwords(self):
        assert normalize_headline("The Fed Holds Rates Steady") == "fed holds rates steady"

    def test_punctuation_and_accents(self):
        assert normalize_headline("Élan's Big Deal!") == "elans big deal"

    def test_same_story_different_punctuation_match(self):
        a = normalize_headline("Fed holds rates steady, signals patience")
        b = normalize_headline("Fed Holds Rates Steady — Signals Patience")
        assert a == b


class TestContentHash:
    def test_deterministic(self):
        assert content_hash("Hello world") == content_hash("Hello world")

    def test_whitespace_and_case_insensitive(self):
        assert content_hash("Hello   world\n") == content_hash("hello world")

    def test_different_content_differs(self):
        assert content_hash("story one") != content_hash("story two")


class TestReadingTime:
    def test_basic(self):
        assert estimate_read_minutes(2200, 220) == 10

    def test_minimum_one_minute(self):
        assert estimate_read_minutes(10, 220) == 1

    def test_zero_words(self):
        assert estimate_read_minutes(0) == 0

    def test_invalid_wpm(self):
        import pytest

        with pytest.raises(ValueError):
            estimate_read_minutes(100, 0)

    def test_word_count(self):
        assert word_count("one two three") == 3


class TestRepairCitationUrl:
    """drn pseudo-hrefs ("https:archive.newsarticle.X") are document ids,
    not URLs — invisible to the markdown-link regex, they bypassed citation
    validation and read as 'uncited' to the per-source gate (run 17)."""

    def test_pseudo_href_repaired_to_viewer_url(self):
        from app.normalization import repair_citation_url

        repaired = repair_citation_url("https:archive.newsarticle.WP00000020260729em7t0002v")
        assert repaired.startswith("https://global-factiva-com.ezproxy.lib.utexas.edu/")
        assert "accessionno=WP00000020260729em7t0002v" in repaired

    def test_bare_drn_form_repaired(self):
        from app.normalization import repair_citation_url

        repaired = repair_citation_url("drn:archive.newsarticle.NYTF000020260729em7t0004u")
        assert "accessionno=NYTF000020260729em7t0004u" in repaired

    def test_real_urls_pass_through(self):
        from app.normalization import repair_citation_url

        for url in (
            "https://nypost.com/2026/07/29/business/story",
            "https://global-factiva-com.ezproxy.lib.utexas.edu/du/article.aspx?accessionno=X",
        ):
            assert repair_citation_url(url) == url
