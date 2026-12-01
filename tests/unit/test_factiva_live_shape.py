"""Parsing against the *shape* the live Factiva Newsstand actually has.

Derived from a sanitized DOM probe of the authenticated page: hyphenated date
options, `archive.newsarticle.<accession>` hrefs, publication identified by a
logo's alt text, and the real section vocabularies of each paper.
"""

from __future__ import annotations

from datetime import date

from app.collectors.factiva_config import PUBLICATIONS
from app.collectors.factiva_parser import (
    extract_document_id,
    extract_listings,
    latest_edition_date,
    parse_date_text,
)
from app.collectors.factiva_probe import summarize_dom
from tests.fixtures import factiva_pages as fx


class TestFactivaDateFormat:
    def test_hyphenated_dropdown_dates_parse(self):
        """The live dropdowns use 27-Jul-2026, which previously failed."""
        assert parse_date_text("27-Jul-2026") == date(2026, 7, 27)
        assert parse_date_text("05-Jan-2026") == date(2026, 1, 5)
        assert parse_date_text("27-July-2026") == date(2026, 7, 27)

    def test_edition_selection_from_hyphenated_dates(self):
        dates = [date(2026, 7, 27), date(2026, 7, 25), date(2026, 7, 24)]
        assert latest_edition_date(dates, date(2026, 7, 27)) == date(2026, 7, 27)

    def test_previously_supported_formats_still_work(self):
        assert parse_date_text("27 July 2026") == date(2026, 7, 27)
        assert parse_date_text("July 27, 2026") == date(2026, 7, 27)
        assert parse_date_text("2026-07-27") == date(2026, 7, 27)


class TestNewsstandDocumentIds:
    def test_archive_newsarticle_href_form(self):
        """Live headline links: archive.newsarticle.<accession number>."""
        assert (
            extract_document_id("archive.newsarticle.J000000020260727em7r0001j")
            == "J000000020260727em7r0001j"
        )

    def test_single_letter_prefix_accession(self):
        assert (
            extract_document_id("", "Document J000000020260727em7r0001j")
            == "J000000020260727em7r0001j"
        )

    def test_classic_accession_still_extracted(self):
        assert (
            extract_document_id("/ha/default.aspx?an=WSJO000020260727ek7r0001s")
            == "WSJO000020260727ek7r0001s"
        )

    def test_non_article_href_yields_nothing(self):
        assert extract_document_id("/sb/SimpleSearch.aspx") == ""
        assert extract_document_id("/ht/default.aspx") == ""


class TestLiveShapeListings:
    def test_headlines_extracted_with_ids(self):
        listings = extract_listings(fx.live_shape_newsstand())
        by_headline = {listing.headline: listing for listing in listings}
        merger = next(h for h in by_headline if "Sixteen Billion" in h)
        assert by_headline[merger].document_id == "J000000020260727em7r0001j"

    def test_navigation_links_not_treated_as_articles(self):
        listings = extract_listings(fx.live_shape_newsstand())
        headlines = {listing.headline.lower() for listing in listings}
        assert "home" not in headlines
        assert "search" not in headlines
        assert "alerts" not in headlines


class TestLiveSectionVocabularies:
    def test_wsj_sections_resolve(self):
        wsj = PUBLICATIONS["wsj"]
        available = ["Business & Finance", "Front Page", "Heard On The Street", "Worldwide"]
        assert wsj.resolve_section(available, "Front Page") == "Front Page"
        assert wsj.resolve_section(available, "Business & Finance") == "Business & Finance"
        assert wsj.resolve_section(available, "World") == "Worldwide"

    def test_nyt_desk_naming_resolves(self):
        nyt = PUBLICATIONS["nyt"]
        available = ["Business/Financial Desk", "Foreign Desk", "Front Page", "Book Review"]
        assert nyt.resolve_section(available, "Front Page") == "Front Page"
        assert nyt.resolve_section(available, "Business & Finance") == "Business/Financial Desk"
        assert nyt.resolve_section(available, "World") == "Foreign Desk"

    def test_wapo_sections_resolve(self):
        wapo = PUBLICATIONS["wapo"]
        available = ["A Section", "Business", "Front Page", "Metro", "Style"]
        assert wapo.resolve_section(available, "Front Page") == "Front Page"
        assert wapo.resolve_section(available, "Business & Finance") == "Business"

    def test_wapo_world_resolves_to_a_section(self):
        """The Post's dropdown carries no World entry at all — it files its
        national and foreign report in "A Section". That label was only a
        FRONT PAGE alias, and the exact match on WaPo's literal "Front Page"
        always won, so A Section was unreachable and WaPo collected Front Page
        + Business alone: 2-4 articles a day, and the most frequent cause of a
        drafted brief (sections_missing ['World'] on 07-29, 08-04, 08-05,
        08-12, 08-13).
        """
        wapo = PUBLICATIONS["wapo"]
        available = ["A Section", "Business", "Front Page", "Metro", "Style"]
        assert wapo.resolve_section(available, "World") == "A Section"

    def test_wapo_world_prefers_a_real_world_section_when_one_exists(self):
        wapo = PUBLICATIONS["wapo"]
        assert wapo.resolve_section(["A Section", "World News"], "World") == "World News"

    def test_sibling_papers_do_not_inherit_the_wapo_mapping(self):
        """WSJ and NYT share _COMMON_ALIASES; the Post's fallback is its own."""
        for key in ("wsj", "nyt"):
            assert "A Section" not in PUBLICATIONS[key].section_aliases["World"]

    def test_a_section_serves_as_front_page_when_needed(self):
        wapo = PUBLICATIONS["wapo"]
        assert wapo.resolve_section(["A Section", "Metro"], "Front Page") == "A Section"

    def test_front_page_and_world_can_collide_on_one_section(self):
        """A Section answers BOTH desired sections when an edition renders no
        literal Front Page. That collision is real and deliberate, which is why
        `_collect_listings` refuses to visit one resolved section twice —
        re-walking the same rows would trip the section-switch overlap guard.
        """
        wapo = PUBLICATIONS["wapo"]
        available = ["A Section", "Metro"]
        assert wapo.resolve_section(available, "Front Page") == "A Section"
        assert wapo.resolve_section(available, "World") == "A Section"

    def test_unrelated_sections_still_rejected(self):
        wsj = PUBLICATIONS["wsj"]
        assert wsj.resolve_section(["Sports", "Weather"], "Front Page") is None


class TestLiveShapeColumnDetection:
    """The live columns name their publication with a logo alt attribute."""

    def _blocks(self):
        from app.collectors.factiva_parser import find_publication_blocks

        return find_publication_blocks(fx.live_shape_newsstand(), list(PUBLICATIONS.values()))

    def test_columns_found_via_logo_alt_text(self):
        blocks = self._blocks()
        assert {"wsj", "nyt", "wapo"} <= set(blocks)

    def test_each_column_gets_its_own_sections(self):
        blocks = self._blocks()
        assert "Heard On The Street" in blocks["wsj"].sections
        assert "Business/Financial Desk" in blocks["nyt"].sections
        assert "A Section" in blocks["wapo"].sections
        # No cross-contamination between columns.
        assert "A Section" not in blocks["wsj"].sections
        assert "Heard On The Street" not in blocks["wapo"].sections

    def test_hyphenated_edition_dates_parsed_per_column(self):
        blocks = self._blocks()
        assert blocks["wsj"].dates[0] == date(2026, 7, 27)
        assert blocks["nyt"].dates[0] == date(2026, 7, 26)
        assert latest_edition_date(blocks["wsj"].dates, date(2026, 7, 27)) == date(2026, 7, 27)

    def test_listings_scoped_to_each_column(self):
        blocks = self._blocks()
        wsj = extract_listings("", container=blocks["wsj"].node)
        wapo = extract_listings("", container=blocks["wapo"].node)
        assert any("Sixteen Billion" in listing.headline for listing in wsj)
        assert all("Rate Decision" not in listing.headline for listing in wsj)
        assert any("Rate Decision" in listing.headline for listing in wapo)

    def test_article_source_label_does_not_create_a_phantom_column(self):
        """ "Financial Times" appears as a Recent-Headlines source label; it
        must not be mistaken for a Newsstand column."""
        blocks = self._blocks()
        assert "ft" not in blocks


class TestUnlabeledColumnIdentification:
    """The live columns carry no publication label — only their section
    vocabulary identifies them."""

    def _blocks(self):
        from app.collectors.factiva_parser import find_publication_blocks

        return find_publication_blocks(fx.live_unlabeled_newsstand(), list(PUBLICATIONS.values()))

    def test_all_three_papers_identified_by_sections(self):
        blocks = self._blocks()
        assert {"wsj", "nyt", "wapo"} <= set(blocks)

    def test_each_column_maps_to_the_right_paper(self):
        blocks = self._blocks()
        assert "Heard On The Street" in blocks["wsj"].sections
        assert "Business/Financial Desk" in blocks["nyt"].sections
        assert "Local Living" in blocks["wapo"].sections
        # And not to each other.
        assert "Local Living" not in blocks["wsj"].sections
        assert "Heard On The Street" not in blocks["nyt"].sections

    def test_dates_and_listings_scoped_per_column(self):
        blocks = self._blocks()
        assert blocks["wsj"].dates[0] == date(2026, 7, 27)
        assert blocks["nyt"].dates[0] == date(2026, 7, 26)
        wsj = extract_listings("", container=blocks["wsj"].node)
        assert any("Sixteen Billion" in listing.headline for listing in wsj)
        assert all("Rate Decision" not in listing.headline for listing in wsj)

    def test_ft_source_label_still_creates_no_phantom_column(self):
        assert "ft" not in self._blocks()

    def test_desired_sections_resolve_on_identified_columns(self):
        blocks = self._blocks()
        wsj_cfg, nyt_cfg = PUBLICATIONS["wsj"], PUBLICATIONS["nyt"]
        assert wsj_cfg.resolve_section(blocks["wsj"].sections, "Front Page") == "Front Page"
        assert (
            nyt_cfg.resolve_section(blocks["nyt"].sections, "Business & Finance")
            == "Business/Financial Desk"
        )

    def test_display_name_notes_how_it_was_identified(self):
        assert "identified by sections" in self._blocks()["wsj"].display_name


class TestJavascriptViewAll:
    """The live "View All" control is href="javascript:void(0);" — a script
    handler. Navigating to it aborted the page and killed all three papers."""

    def test_navigable_href_classification(self):
        from app.collectors.factiva_parser import is_navigable_href

        for bad in (
            "javascript:void(0);",
            "JAVASCRIPT:doThing()",
            "#",
            "#top",
            "",
            "  ",
            "mailto:x@example.com",
            "about:blank",
        ):
            assert not is_navigable_href(bad), bad
        for good in ("/np/viewall.aspx?pub=WSJ", "https://x.example/a", "relative/path"):
            assert is_navigable_href(good), good

    def test_js_view_all_is_not_captured_as_a_url(self):
        from app.collectors.factiva_parser import find_publication_blocks

        blocks = find_publication_blocks(fx.live_unlabeled_newsstand(), list(PUBLICATIONS.values()))
        for key in ("wsj", "nyt", "wapo"):
            assert blocks[key].view_all_url == ""

    def test_real_view_all_url_still_captured(self):
        from app.collectors.factiva_parser import find_publication_blocks

        blocks = find_publication_blocks(fx.newsstand(), list(PUBLICATIONS.values()))
        assert "viewall" in blocks["wsj"].view_all_url

    def test_js_next_link_yields_no_pagination(self):
        from app.collectors.factiva_parser import find_next_page_url

        html = '<html><body><a href="javascript:nextPage();">Next</a></body></html>'
        assert find_next_page_url(html) == ""


class TestSectionFingerprints:
    def test_signature_scores_are_publication_specific(self):
        wsj_sections = ["Heard On The Street", "Business & Finance", "Worldwide"]
        assert PUBLICATIONS["wsj"].signature_score(wsj_sections) >= 2
        assert PUBLICATIONS["wapo"].signature_score(wsj_sections) == 0

    def test_wapo_vocabulary(self):
        wapo_sections = ["A Section", "Local Living", "Metro", "Style"]
        assert PUBLICATIONS["wapo"].signature_score(wapo_sections) >= 3
        assert PUBLICATIONS["nyt"].signature_score(wapo_sections) == 0

    def test_generic_sections_do_not_identify_anyone(self):
        generic = ["Front Page", "News", "Sports"]
        for config in PUBLICATIONS.values():
            assert config.signature_score(generic) < 2

    def test_labeled_columns_still_win_over_fingerprints(self):
        """When a column *is* labeled, that identification is used."""
        from app.collectors.factiva_parser import find_publication_blocks

        blocks = find_publication_blocks(fx.newsstand(), list(PUBLICATIONS.values()))
        assert "identified by sections" not in blocks["wsj"].display_name


class TestProbeColumnIdentity:
    def test_probe_reports_column_logo_alt_text(self):
        """The publication name lives in a logo alt attribute, not in text."""
        outline = summarize_dom(fx.live_shape_newsstand())
        columns = "\n".join(outline.newsstand_columns)
        assert "column #0" in columns
        assert "The Wall Street Journal" in columns
        assert "27-Jul-2026" in columns or "Business & Finance" in columns

    def test_probe_lists_image_alts(self):
        outline = summarize_dom(fx.live_shape_newsstand())
        joined = " ".join(outline.image_alts)
        for name in ("The Wall Street Journal", "The New York Times", "The Washington Post"):
            assert name in joined

    def test_probe_finds_three_newsstand_columns(self):
        outline = summarize_dom(fx.live_shape_newsstand())
        assert len(outline.newsstand_columns) == 6  # 3 section + 3 date selects
