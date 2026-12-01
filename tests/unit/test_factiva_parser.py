"""Factiva HTML parsing against synthetic fixtures (no real Factiva markup)."""

from __future__ import annotations

from datetime import date

import pytest

from app.collectors.factiva_config import PUBLICATIONS, resolve_publication_keys
from app.collectors.factiva_parser import (
    PageKind,
    classify_page,
    extract_document_id,
    extract_listings,
    find_next_page_url,
    find_publication_blocks,
    is_article_trigger_href,
    latest_edition_date,
    parse_article,
    parse_date_text,
    strip_session_params,
)
from tests.fixtures import factiva_pages as fx

ALL_CONFIGS = list(PUBLICATIONS.values())
TODAY = date(2026, 7, 27)


class TestPageClassification:
    def test_newsstand(self):
        assert classify_page(fx.newsstand()) == PageKind.NEWSSTAND

    def test_article(self):
        assert classify_page(fx.article()) == PageKind.ARTICLE

    def test_login(self):
        assert classify_page(fx.login_page()) == PageKind.LOGIN

    def test_ut_sso_redirect(self):
        assert classify_page(fx.sso_redirect_page()) == PageKind.SSO_REDIRECT

    def test_captcha_is_challenge(self):
        assert classify_page(fx.captcha_page()) == PageKind.CHALLENGE

    def test_access_denied(self):
        assert classify_page(fx.access_denied_page()) == PageKind.ACCESS_DENIED

    def test_empty_edition(self):
        assert classify_page(fx.empty_edition_page()) == PageKind.EMPTY_EDITION

    def test_changed_dom_on_factiva_is_layout_problem_not_auth(self):
        """Factiva branding present but the DOM unfamiliar => layout, not auth."""
        kind = classify_page(fx.changed_dom_page())
        assert kind == PageKind.FACTIVA_UNRECOGNIZED
        assert kind not in (PageKind.LOGIN, PageKind.SSO_REDIRECT)

    def test_unrelated_page_is_unknown(self):
        html = "<html><head><title>Some Site</title></head><body><p>hi</p></body></html>"
        assert classify_page(html) == PageKind.UNKNOWN


class TestPublicationDetection:
    def test_finds_all_four_when_present(self):
        blocks = find_publication_blocks(fx.newsstand(), ALL_CONFIGS)
        assert set(blocks) == {"wsj", "nyt", "wapo", "ft"}
        assert "Wall Street Journal" in blocks["wsj"].display_name

    def test_ft_missing_from_page_one(self):
        blocks = find_publication_blocks(fx.newsstand(include_ft=False), ALL_CONFIGS)
        assert "ft" not in blocks
        assert {"wsj", "nyt", "wapo"} <= set(blocks)

    def test_ft_found_on_second_carousel_page(self):
        blocks = find_publication_blocks(fx.newsstand_page_two(), ALL_CONFIGS)
        assert "ft" in blocks

    def test_sections_and_dates_are_per_publication(self):
        blocks = find_publication_blocks(fx.newsstand(), ALL_CONFIGS)
        assert "Business & Finance" in blocks["wsj"].sections
        assert "Companies & Markets" in blocks["ft"].sections
        # A column must not absorb another publication's sections.
        assert "Companies & Markets" not in blocks["wsj"].sections
        assert blocks["wsj"].dates == [date(2026, 7, 27), date(2026, 7, 26)]

    def test_view_all_url_detected(self):
        blocks = find_publication_blocks(fx.newsstand(), ALL_CONFIGS)
        assert "viewall" in blocks["wsj"].view_all_url
        assert blocks["nyt"].view_all_url == ""

    def test_column_scoping_isolates_listings(self):
        blocks = find_publication_blocks(fx.newsstand(), ALL_CONFIGS)
        wsj = extract_listings("", container=blocks["wsj"].node)
        nyt = extract_listings("", container=blocks["nyt"].node)
        assert any("Federal Reserve Holds" in listing.headline for listing in wsj)
        assert all("Senate Advances" not in listing.headline for listing in wsj)
        assert any("Senate Advances" in listing.headline for listing in nyt)


class TestSectionResolution:
    def test_exact_match(self):
        wsj = PUBLICATIONS["wsj"]
        assert (
            wsj.resolve_section(["Front Page", "Business & Finance"], "Front Page") == "Front Page"
        )

    def test_alias_match(self):
        nyt = PUBLICATIONS["nyt"]
        # NYT labels it "Business"; we asked for "Business & Finance".
        assert nyt.resolve_section(["Front Page", "Business"], "Business & Finance") == "Business"

    def test_ampersand_and_spacing_tolerance(self):
        wsj = PUBLICATIONS["wsj"]
        assert (
            wsj.resolve_section(["Business and Finance"], "Business & Finance")
            == "Business and Finance"
        )

    def test_missing_section_returns_none(self):
        wsj = PUBLICATIONS["wsj"]
        assert wsj.resolve_section(["Front Page", "Sports"], "Markets") is None

    def test_front_page_flagging(self):
        wsj = PUBLICATIONS["wsj"]
        assert wsj.is_front_page("Front Page")
        assert not wsj.is_front_page("Business & Finance")

    def test_publication_key_aliases(self):
        assert resolve_publication_keys("wsj,nyt,wapo,ft") == ["wsj", "nyt", "wapo", "ft"]
        assert resolve_publication_keys("ny_times, washington_post") == ["nyt", "wapo"]
        assert resolve_publication_keys("wsj,wsj,bogus") == ["wsj"]


class TestEditionDate:
    def test_newest_on_or_before_today(self):
        dates = [date(2026, 7, 26), date(2026, 7, 27), date(2026, 7, 28)]
        assert latest_edition_date(dates, TODAY) == TODAY

    def test_falls_back_to_older_edition(self):
        dates = [date(2026, 7, 24), date(2026, 7, 23)]
        assert latest_edition_date(dates, TODAY) == date(2026, 7, 24)

    def test_no_dates(self):
        assert latest_edition_date([], TODAY) is None

    def test_stale_fixture_edition(self):
        blocks = find_publication_blocks(fx.newsstand_stale_dates(), ALL_CONFIGS)
        assert latest_edition_date(blocks["wsj"].dates, TODAY) == date(2026, 7, 24)

    def test_date_formats(self):
        assert parse_date_text("27 July 2026") == TODAY
        assert parse_date_text("July 27, 2026") == TODAY
        assert parse_date_text("2026-07-27") == TODAY
        assert parse_date_text("07/27/2026") == TODAY
        assert parse_date_text("not a date") is None


class TestListingExtraction:
    def test_extracts_metadata(self):
        blocks = find_publication_blocks(fx.newsstand(), ALL_CONFIGS)
        listings = extract_listings("", container=blocks["wsj"].node)
        first = listings[0]
        assert first.headline.startswith("Federal Reserve Holds")
        assert first.document_id == "WSJO000020260727ek7r0001s"
        assert first.byline == "Jane Reporter"
        assert first.published_date == TODAY
        assert first.position == 0
        assert "wsj.com" in first.publisher_url

    def test_session_params_stripped_from_urls(self):
        blocks = find_publication_blocks(fx.newsstand(), ALL_CONFIGS)
        listings = extract_listings("", container=blocks["wsj"].node)
        assert all("sessionId" not in listing.factiva_url for listing in listings)
        assert "an=WSJO000020260727ek7r0001s" in listings[0].factiva_url

    def test_navigation_links_excluded(self):
        blocks = find_publication_blocks(fx.newsstand(), ALL_CONFIGS)
        listings = extract_listings("", container=blocks["wsj"].node)
        headlines = [listing.headline.lower() for listing in listings]
        assert "view all" not in headlines
        assert "sign out" not in headlines

    def test_view_all_page_and_pagination(self):
        listings = extract_listings(fx.view_all(page=1))
        assert len(listings) >= 4
        next_url = find_next_page_url(fx.view_all(page=1))
        assert "page=2" in next_url
        assert find_next_page_url(fx.view_all(page=2)) == ""

    def test_repeated_listing_on_same_page_collapses(self):
        listings = extract_listings(fx.article_with_duplicate_update())
        ids = [listing.document_id for listing in listings]
        assert ids.count("WSJO000020260727ek7r0001s") == 1

    def test_empty_edition_yields_no_listings(self):
        blocks = find_publication_blocks(fx.empty_edition_page(), ALL_CONFIGS)
        assert extract_listings("", container=blocks["wsj"].node) == []


class TestDocumentId:
    def test_from_an_param(self):
        assert (
            extract_document_id("/ha/default.aspx?an=WSJO000020260727ek7r0001s")
            == "WSJO000020260727ek7r0001s"
        )

    def test_from_accession_number_param(self):
        assert (
            extract_document_id("/x?accessionNumber=NYTF000020260727ek7r0101a")
            == "NYTF000020260727ek7r0101a"
        )

    def test_from_surrounding_text(self):
        assert (
            extract_document_id("", "Document FTFT000020260727ek7r0301f")
            == "FTFT000020260727ek7r0301f"
        )

    def test_absent(self):
        assert extract_document_id("/np/default.aspx", "no identifier here") == ""

    def test_strip_session_params_keeps_content_params(self):
        cleaned = strip_session_params("https://x.example/a?an=ABC123&sessionId=zz&page=2")
        assert "sessionId" not in cleaned
        assert "an=ABC123" in cleaned and "page=2" in cleaned


class TestArticleParsing:
    def test_extracts_body_and_metadata(self):
        parsed = parse_article(
            fx.article(), page_url="/ha/default.aspx?an=WSJO000020260727ek7r0001s"
        )
        assert parsed.ok
        assert parsed.headline.startswith("Federal Reserve Holds")
        assert parsed.byline == "Jane Reporter"
        assert parsed.section == "Front Page"
        assert parsed.published_date == TODAY
        assert parsed.document_id == "WSJO000020260727ek7r0001s"
        assert parsed.word_count > 120

    def test_boilerplate_removed(self):
        parsed = parse_article(fx.article())
        body = parsed.body_text.lower()
        assert "all rights reserved" not in body
        assert "document wsjo" not in body
        assert "related results" not in body
        assert "save to list" not in body
        assert "1,024 words" not in parsed.body_text

    def test_paragraph_boundaries_preserved(self):
        parsed = parse_article(fx.article(paragraphs=5))
        assert parsed.body_text.count("\n\n") >= 4

    def test_truncated_preview_rejected(self):
        parsed = parse_article(fx.article_truncated())
        assert not parsed.ok
        assert parsed.reject_reason == "truncated_preview"

    def test_media_only_rejected_as_too_short(self):
        parsed = parse_article(fx.article_media_only())
        assert not parsed.ok
        assert "too_short" in parsed.reject_reason

    def test_login_page_rejected(self):
        parsed = parse_article(fx.login_page())
        assert not parsed.ok
        assert parsed.reject_reason == PageKind.LOGIN.value

    def test_captcha_rejected(self):
        parsed = parse_article(fx.captcha_page())
        assert not parsed.ok
        assert parsed.reject_reason == PageKind.CHALLENGE.value

    def test_access_denied_rejected(self):
        parsed = parse_article(fx.access_denied_page())
        assert not parsed.ok
        assert parsed.reject_reason == PageKind.ACCESS_DENIED.value

    def test_search_results_not_treated_as_article(self):
        parsed = parse_article(fx.view_all())
        assert not parsed.ok


class TestArticleModal:
    """The Newsstand's popup viewer — the live article view for WSJ/NYT/WaPo."""

    def test_open_modal_classified_as_article(self):
        assert classify_page(fx.article_modal()) == PageKind.ARTICLE

    def test_loading_modal_still_reads_as_newsstand(self):
        assert classify_page(fx.article_modal_loading()) == PageKind.NEWSSTAND

    def test_body_read_from_modal_only(self):
        parsed = parse_article(fx.article_modal(paragraphs=8))
        assert parsed.ok
        assert parsed.word_count > 120
        # Nothing from the Newsstand behind the popup may bleed into the body.
        assert "Central Bank Keeps Rates Unchanged" not in parsed.body_text
        assert "Rate Decision Prolongs Squeeze" not in parsed.body_text

    def test_modal_metadata_line_stripped_from_body(self):
        parsed = parse_article(fx.article_modal())
        assert "842 words" not in parsed.body_text
        assert "All Rights Reserved" not in parsed.body_text

    def test_document_id_read_from_modal_text(self):
        parsed = parse_article(fx.article_modal(doc_id="J000000020260727em7r0001j"))
        assert parsed.document_id == "J000000020260727em7r0001j"

    def test_modal_names_its_own_publication(self):
        from app.collectors.factiva_config import attribution_sources

        parsed = parse_article(fx.article_modal(), sources=attribution_sources())
        assert parsed.source_key == "wsj"

    def test_modal_naming_another_paper_detected(self):
        from app.collectors.factiva_config import attribution_sources

        parsed = parse_article(
            fx.article_modal(source="The New York Times"), sources=attribution_sources()
        )
        assert parsed.source_key == "nyt"

    def test_div_body_modal_classified_and_parsed(self):
        """Live regression: a popup drawing its body with <div> blocks parsed
        as "not an article" and the paper extracted nothing."""
        from app.collectors.factiva_config import attribution_sources

        page = fx.article_modal_div_body()
        assert classify_page(page) == PageKind.ARTICLE
        parsed = parse_article(page, sources=attribution_sources())
        assert parsed.ok, parsed.reject_reason
        assert parsed.word_count > 120
        assert parsed.source_key == "wapo"
        assert parsed.document_id == "WAPO000020260727ek7r0201d"
        assert "842 words" not in parsed.body_text

    def test_source_not_read_from_background_rows(self):
        """The Newsstand rows behind the popup name other papers; the modal
        naming nothing must yield no source claim, not a background row's."""
        from app.collectors.factiva_config import attribution_sources

        page = fx.article_modal(source="Some Unconfigured Paper")
        parsed = parse_article(page, sources=attribution_sources())
        assert parsed.source_key == ""


class TestChromeHeadline:
    def test_site_title_never_becomes_a_headline(self):
        """Live regression: the article viewer's <title> is "Factiva", and
        four articles shipped under that name in the first brief."""
        page = (
            "<html><head><title>Factiva</title></head><body>"
            '<div id="articleContent">'
            + "".join(
                f"<p>Paragraph {i} of the synthetic story body carries enough words "
                "to pass the extraction gate comfortably in testing.</p>"
                for i in range(12)
            )
            + "</div></body></html>"
        )
        parsed = parse_article(page)
        assert parsed.ok
        assert parsed.headline == ""  # the listing's headline wins downstream


class TestRawHref:
    def test_raw_href_keeps_params_stored_url_strips_them(self):
        """The article viewer may need the very parameters the stored URL
        strips (live: stripped /du/article.aspx URLs opened empty pages)."""
        listings = extract_listings(fx.newsstand(), base_url="https://x.example")
        target = next(item for item in listings if "sessionId" in item.raw_href)
        assert "sessionId" not in target.factiva_url
        assert target.raw_href.startswith("https://x.example")


class TestArticleTriggerHref:
    def test_hash_href_is_a_trigger(self):
        assert is_article_trigger_href("#")

    def test_javascript_href_is_a_trigger(self):
        assert is_article_trigger_href("javascript:void(0);")

    def test_newsstand_pseudo_target_is_a_trigger(self):
        assert is_article_trigger_href("archive.newsarticle.J000000020260727em7r0001j")

    def test_absolutized_pseudo_target_is_a_trigger(self):
        assert is_article_trigger_href(
            "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/"
            "archive.newsarticle.J000000020260727em7r0001j"
        )

    def test_real_article_url_is_not_a_trigger(self):
        assert not is_article_trigger_href("/ha/default.aspx?an=WSJO000020260727ek7r0001s")

    def test_empty_href_is_not_a_trigger(self):
        assert not is_article_trigger_href("")


class TestLeadOnlyExtraction:
    """FT, live 2026-09-28: rows announcing full-length articles extracted
    ~40 words and were rejected as too_short. These are the parser paths
    that produce exactly that from a page which does hold the full text."""

    LEAD_START = "Synthetic regulators signalled on Tuesday"

    def test_lead_container_does_not_hide_a_later_body_container(self):
        parsed = parse_article(fx.article_lead_container_then_body())
        assert parsed.ok, parsed.reject_reason
        assert parsed.word_count > 300
        assert "Paragraph 6 adds further detail" in parsed.body_text

    def test_lead_paragraph_does_not_hide_a_block_drawn_body(self):
        parsed = parse_article(fx.article_lead_p_body_blocks())
        assert parsed.ok, parsed.reject_reason
        assert parsed.body_text.startswith(self.LEAD_START)
        assert "Block 6 adds detail" in parsed.body_text
        # The headline is not repeated as a body paragraph.
        assert "Payments Review Nears Its Conclusion" not in parsed.body_text

    def test_body_outside_the_lead_container_is_read_from_the_page_flow(self):
        parsed = parse_article(fx.article_lead_container_body_outside())
        assert parsed.ok, parsed.reject_reason
        assert parsed.body_text.startswith(self.LEAD_START)
        assert "Paragraph 6 adds further detail" in parsed.body_text

    def test_genuine_lead_only_view_is_still_rejected_and_says_so(self):
        parsed = parse_article(fx.article_lead_only(announced=842))
        assert not parsed.ok
        assert parsed.reject_reason.startswith("too_short (")
        assert "page announces 842" in parsed.reject_reason

    def test_short_page_without_an_announced_length_keeps_the_plain_reason(self):
        parsed = parse_article(fx.article_media_only())
        assert not parsed.ok
        assert "announces" not in parsed.reject_reason

    def test_full_article_unchanged(self):
        """The common shape is untouched: same paragraphs as before."""
        parsed = parse_article(fx.article(paragraphs=6))
        assert parsed.ok
        assert parsed.body_text.count("\n\n") == 5


class TestPageFlowFallback:
    """M4: the whole-page <p> fallback must not assemble an 'article' out of
    navigation, legal notices and related-content blurbs."""

    def test_chrome_heavy_page_announcing_an_article_is_rejected(self):
        parsed = parse_article(fx.article_lead_with_page_chrome(announced=842))
        assert not parsed.ok
        assert parsed.reject_reason.startswith("too_short (")
        assert "page announces 842" in parsed.reject_reason

    def test_chrome_heavy_page_without_an_announced_length_is_rejected(self):
        """Even with no announced length, nav/header/footer/aside/related
        containers never feed the page flow."""
        parsed = parse_article(fx.article_lead_with_page_chrome(announced=None))
        assert not parsed.ok
        assert parsed.reject_reason.startswith("too_short (")

    def test_unmarked_legal_text_far_below_the_announced_length_is_rejected(self):
        parsed = parse_article(fx.article_lead_with_unmarked_legal(announced=842))
        assert not parsed.ok
        assert "page announces 842" in parsed.reject_reason

    def test_page_flow_holding_most_of_the_announced_length_is_accepted(self):
        """The same unmarked page is a real article when it carries the
        length it announces (here: announced 200, flow ~190)."""
        parsed = parse_article(fx.article_lead_with_unmarked_legal(announced=200))
        assert parsed.ok, parsed.reject_reason

    def test_page_flow_ignores_short_paragraphs(self):
        parsed = parse_article(fx.article_lead_container_body_outside())
        assert parsed.ok, parsed.reject_reason
        assert "Document FTFTA" not in parsed.body_text


class TestDuoMarker:
    def test_article_mentioning_a_duopoly_is_not_a_sign_in_page(self):
        """'duo' inside 'duopoly', plus EZproxy's injected utexas host, read
        as a UT sign-in page and the article was rejected as sso_redirect."""
        html = fx.ezproxy_article_mentioning_duopoly()
        assert classify_page(html) == PageKind.ARTICLE
        parsed = parse_article(html)
        assert parsed.ok, parsed.reject_reason
        assert "duopoly" in parsed.body_text

    def test_real_duo_prompt_is_still_sso(self):
        """Detection of an actual Duo prompt is not narrowed."""
        html = (
            "<html><head><title>UT Austin</title></head><body>"
            "<script>var h='enterprise.login.utexas.edu';</script>"
            "<h1>Two-step login</h1><p>Approve the request in Duo to continue.</p>"
            "</body></html>"
        )
        assert classify_page(html) == PageKind.SSO_REDIRECT
        assert parse_article(html).reject_reason == PageKind.SSO_REDIRECT.value

    def test_article_mentioning_a_dynamic_duo_is_not_a_sign_in_page(self):
        """'duo' as a whole word in story text is not a Duo prompt."""
        html = fx.ezproxy_article_mentioning(
            "Investors called the two synthetic chief executives a dynamic duo whose "
            "partnership steadied the lender through a difficult quarter of results."
        )
        assert classify_page(html) == PageKind.ARTICLE
        parsed = parse_article(html)
        assert parsed.ok, parsed.reject_reason
        assert "dynamic duo" in parsed.body_text

    @pytest.mark.parametrize(
        "prompt",
        [
            "Verify with Duo to finish signing in.",
            "A Duo Push was sent to your registered device.",
            "Open Duo Mobile and approve the login request.",
            "Protected by Duo Security.",
        ],
    )
    def test_duo_prompt_phrases_are_sso(self, prompt):
        html = (
            "<html><head><title>UT Austin</title></head><body>"
            "<script>var h='enterprise.login.utexas.edu';</script>"
            f"<h1>Two-step login</h1><p>{prompt}</p>"
            "</body></html>"
        )
        assert classify_page(html) == PageKind.SSO_REDIRECT

    def test_sso_fixture_still_sso(self):
        assert classify_page(fx.sso_redirect_page()) == PageKind.SSO_REDIRECT
