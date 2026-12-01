"""Source-restricted Factiva search: query building and row attribution.

The Financial Times has no Newsstand column on this account, so it is
collected from a search results page — a page that is *not* scoped to one
publication. These tests pin the rule that keeps that safe: a row is credited
to the FT only when the page shows it belongs to the FT.
"""

from __future__ import annotations

from app.collectors.factiva_config import attribution_sources, get_publication
from app.collectors.factiva_parser import captcha_frames, extract_listings, match_source_label
from app.collectors.factiva_search import (
    AttributionOutcome,
    attribute_results,
    build_source_query,
    is_data_page,
    normalize_source_codes,
)
from tests.fixtures import factiva_pages as fx


def _rows(html: str):
    return extract_listings(html, base_url="https://x.example/sb/", sources=attribution_sources())


class TestQueryBuilding:
    def test_builds_source_restriction(self):
        assert build_source_query(["ftfta", "ftcom"]) == "rst=ftfta or rst=ftcom"

    def test_accepts_comma_separated_string(self):
        assert build_source_query("ftfta, ftcom") == "rst=ftfta or rst=ftcom"

    def test_duplicates_collapse_and_order_is_kept(self):
        assert normalize_source_codes("ftcom,ftfta,ftcom") == ["ftcom", "ftfta"]

    def test_non_code_input_is_never_placed_in_the_query(self):
        """The search box is an input boundary: only source codes go in."""
        query = build_source_query(["ft fta", "rst=x or 1=1", "<script>", "ftfta"])
        assert query == "rst=ftfta"

    def test_no_usable_code_yields_no_query(self):
        """Better to report a config problem than run an unrestricted search."""
        assert build_source_query([]) == ""
        assert build_source_query(["!!"]) == ""

    def test_ft_ships_with_codes_and_other_titles_do_not(self):
        assert get_publication("ft").search_source_codes
        for key in ("wsj", "nyt", "wapo"):
            assert not get_publication(key).search_source_codes


class TestBotDetection:
    """Factiva runs a reCAPTCHA on its search results. It is detected so the
    run can stop when challenged — it is never touched, solved, or evaded."""

    def test_recaptcha_frames_are_recognized(self):
        frames = captcha_frames(
            [
                "https://global-factiva-com.ezproxy.lib.utexas.edu/ha/default.aspx",
                "https://www.google.com/recaptcha/api2/anchor",
                "https://www.google.com/recaptcha/api2/bframe",
            ]
        )
        assert len(frames) == 2

    def test_ordinary_frames_are_not_flagged(self):
        assert captcha_frames(["https://x.example/ha/blank.aspx", "", "blank"]) == []

    def test_other_challenge_vendors_recognized(self):
        assert captcha_frames(["https://challenges.cloudflare.com/turnstile/v0/api"])
        assert captcha_frames(["https://hcaptcha.com/captcha/v1"])


class TestSourceLabelMatching:
    SOURCES = attribution_sources()

    def test_identifies_publication_from_a_row(self):
        assert (
            match_source_label("27 July 2026 | Financial Times | 812 words", self.SOURCES) == "ft"
        )
        assert match_source_label("The Wall Street Journal | 400 words", self.SOURCES) == "wsj"

    def test_longest_name_wins(self):
        assert match_source_label("The New York Times Magazine", self.SOURCES) == "nyt"

    def test_unknown_source_is_not_guessed(self):
        assert match_source_label("Reuters News | 300 words", self.SOURCES) == ""
        assert match_source_label("", self.SOURCES) == ""

    def test_short_aliases_cannot_match(self):
        """ "FT" inside a headline must not attribute an article to the FT."""
        assert match_source_label("FT rises after WSJ report | Reuters", self.SOURCES) == ""

    def test_listings_carry_no_label_when_no_sources_given(self):
        rows = extract_listings(fx.search_results(), base_url="https://x.example/")
        assert rows and all(not row.source_label for row in rows)


class TestLiveResultsPageShape:
    """Regression for the first live search: 202 rows, 0 naming a publication.

    Two causes, both visible in the probe. The rows collected were the top
    navigation menu — "Market Data Charts" passes any length-based headline
    test — and on the real rows the source name is a link of its own, so the
    walk that looks for "the block holding this headline and no other" treated
    "Financial Times" as a neighbouring headline and stopped just short of it.
    """

    def test_navigation_menu_is_not_collected_as_headlines(self):
        rows = _rows(fx.live_search_results())
        headlines = [row.headline for row in rows]
        for menu_item in ("Market Data Charts", "Suggested Reading", "Customer Service"):
            assert menu_item not in headlines
        assert len(rows) == 3

    def test_source_named_in_a_sibling_link_is_read(self):
        rows = _rows(fx.live_search_results())
        assert [row.source_label for row in rows] == ["ft", "ft", ""]

    def test_only_the_ft_rows_survive(self):
        outcome = attribute_results(_rows(fx.live_search_results()), "ft")
        assert len(outcome.kept) == 2
        assert "Treasury Auction" not in " ".join(row.headline for row in outcome.kept)

    def test_marked_headlines_win_over_the_length_heuristic(self):
        """A page that marks its headlines is read by that marking alone."""
        html = fx.live_search_results(
            rows=fx._live_search_row(
                "A Genuine Headline Here", "FTFT00002026072799z", "Financial Times"
            )
        )
        rows = _rows(html)
        assert [row.headline for row in rows] == ["A Genuine Headline Here"]

    def test_newsstand_pages_without_marked_headlines_still_parse(self):
        """The Newsstand marks headlines differently; it must not regress."""
        assert len(_rows(fx.search_results())) == 3
        assert extract_listings(fx.view_all(page=1), base_url="https://x.example/")


class TestDataPages:
    """The live FT search returned price tables among the articles —
    "CURRENCIES", "WORLD MARKETS AT A GLANCE FT.COM/MARKETSDATA". They are
    genuinely the FT's documents, but they are not journalism and they crowd
    out real reporting in the day's budget."""

    def test_all_capitals_headlines_are_data_pages(self):
        assert is_data_page("CURRENCIES")
        assert is_data_page("WORLD MARKETS AT A GLANCE FT.COM/MARKETSDATA")
        assert is_data_page("BONDS - BENCHMARK GOVERNMENT")

    def test_known_data_phrases_are_caught_in_any_case(self):
        assert is_data_page("World Markets at a Glance")
        assert is_data_page("Managed funds service")

    def test_ordinary_reporting_is_kept(self):
        for headline in (
            "Iran escalation revives fears of inflation and Fed rate rise",
            "Eurozone factory output contracts at fastest pace in a year",
            "Lex: Utilities face a costly decade of grid renewal",
            "US and EU strike deal on steel tariffs",
        ):
            assert not is_data_page(headline), headline

    def test_acronym_headlines_are_not_mistaken_for_data(self):
        assert not is_data_page("EU and UK agree new fishing quotas after talks")
        assert not is_data_page("BP chief warns on refining margins")

    def test_empty_headline_is_not_an_article(self):
        assert is_data_page("")
        assert is_data_page("   ")


class TestAttribution:
    def test_clean_results_are_all_kept(self):
        outcome = attribute_results(_rows(fx.search_results()), "ft")
        assert outcome.own == 3
        assert outcome.foreign == 0
        assert len(outcome.kept) == 3
        assert not outcome.rejected_reason

    def test_other_publications_are_dropped(self):
        rows = _rows(fx.search_results_mixed())
        outcome = attribute_results(rows, "ft")
        assert outcome.foreign == 2
        assert len(outcome.kept) == 3
        assert all(row.source_label == "ft" for row in outcome.kept)
        headlines = " ".join(row.headline for row in outcome.kept)
        assert "Regional Lender" not in headlines  # WSJ
        assert "Senate Advances" not in headlines  # NYT

    def test_unclaimed_rows_are_never_kept(self):
        """Factiva indexes thousands of sources and this app recognizes four.

        A row from a newswire or a sister title is indistinguishable from a
        row whose source simply did not render, so keeping "the leftovers on
        an otherwise clean page" would credit wire copy to the FT the first
        time a source restriction failed to apply. "Unclaimed" means neither
        a printed source name nor a recognized accession-number prefix.
        """
        rows = _rows(fx.search_results())
        rows[1].source_label = ""  # e.g. a Dow Jones Newswires row...
        rows[1].document_id = "DJDN000020260727ek7r0401i"  # ...with a DJ id
        outcome = attribute_results(rows, "ft")
        assert len(outcome.kept) == 2
        assert outcome.unlabeled == 1
        assert all(row.source_label == "ft" for row in outcome.kept)

    def test_unlabeled_row_with_own_id_prefix_is_kept(self):
        """The accession prefix is Factiva's own publisher coding: an FT row
        whose printed name did not render is still provably the FT's."""
        rows = _rows(fx.search_results())
        rows[1].source_label = ""  # FTFT… document id remains
        outcome = attribute_results(rows, "ft")
        assert len(outcome.kept) == 3

    def test_unclaimed_rows_dropped_once_the_page_is_mixed(self):
        rows = _rows(fx.search_results_mixed())
        rows[0].source_label = ""
        rows[0].document_id = "XXXX000020260727ek7r0000x"  # no known prefix
        outcome = attribute_results(rows, "ft")
        assert len(outcome.kept) == 2
        assert outcome.unlabeled == 1

    def test_conflicting_name_and_id_prefix_never_kept(self):
        """A row whose printed name and accession prefix disagree is claimed
        by nobody — misattribution in one direction or the other is certain."""
        rows = _rows(fx.search_results())
        rows[1].document_id = "NYTF000020260727ek7r0101a"  # FT label, NYT id
        outcome = attribute_results(rows, "ft")
        assert len(outcome.kept) == 2
        assert outcome.foreign == 1

    def test_unrecognized_source_never_becomes_this_publication(self):
        """The realistic silent-failure shape: the restriction did not apply,
        so the page is mostly other sources with a little genuine FT."""
        rows = _rows(fx.search_results_unrestricted())
        outcome = attribute_results(rows, "ft")
        assert outcome.foreign == 0  # none of them is a paper we know by name
        assert len(outcome.kept) == 1  # only the row that says Financial Times
        assert outcome.kept[0].source_label == "ft"
        assert outcome.dropped == 3

    def test_wholly_unattributed_page_keeps_nothing(self):
        """A silently failed restriction looks like a successful one. Refuse."""
        outcome = attribute_results(_rows(fx.search_results_unattributed()), "ft")
        assert outcome.kept == []
        assert "no result row named its publication" in outcome.rejected_reason

    def test_page_of_only_other_publications_keeps_nothing(self):
        rows = [row for row in _rows(fx.search_results_mixed()) if row.source_label != "ft"]
        outcome = attribute_results(rows, "ft")
        assert outcome.kept == []
        assert "none from this publication" in outcome.rejected_reason

    def test_empty_results_are_reported_not_crashed(self):
        outcome = attribute_results([], "ft")
        assert outcome.kept == []
        assert outcome.rejected_reason

    def test_a_page_with_no_rows_is_not_an_attribution_failure(self):
        """Live incident 2026-08-07: the FT search settled before its rows
        rendered and the empty page was reported as "no result row named its
        publication (0 rows)" — an attribution diagnosis for a page that had
        nothing to attribute. The two are fixed differently, so they are
        reported differently."""
        outcome = attribute_results([], "ft")
        assert outcome.no_results
        assert "no result rows" in outcome.rejected_reason
        assert "named its publication" not in outcome.rejected_reason

    def test_rows_that_merely_fail_attribution_are_not_flagged_as_empty(self):
        outcome = attribute_results(_rows(fx.search_results_unattributed()), "ft")
        assert not outcome.no_results
        assert "named its publication" in outcome.rejected_reason

    def test_dropped_count(self):
        outcome = AttributionOutcome(own=3, foreign=2, unlabeled=1)
        outcome.kept = [None, None, None]  # type: ignore[list-item]
        assert outcome.dropped == 3


class TestAccessionPrefixVeto:
    """The publisher is coded into every accession number (J… = WSJ, NYTF… =
    NYT, WP… = the Post, FTFT…* = the FT). That prefix is a per-row claim
    that works even when a page renders no source names at all."""

    def test_unlabeled_combined_page_vetoed_by_id_prefixes(self):
        """Live regression (20:27): a combined feed rendered no source names
        and its WSJ/WaPo rows were filed under the NYT — only the
        cross-publication safety net caught it."""
        from app.collectors.factiva_parser import ParsedListing
        from app.collectors.factiva_search import reject_foreign_rows

        rows = [
            ParsedListing(
                headline="United Approached Delta About a Merger",
                document_id="J000000020260727em7r0001j",
            ),
            ParsedListing(
                headline="Gaza Board of Peace lowers ambitions as plans fizzle",
                document_id="WP00000020260728em7s0005l",
            ),
            ParsedListing(
                headline="A Times story whose source name did not render",
                document_id="NYTF000020260726em7q00054",
            ),
        ]
        outcome = reject_foreign_rows(rows, "nyt")
        assert [row.document_id for row in outcome.kept] == ["NYTF000020260726em7q00054"]

    def test_unknown_prefix_makes_no_claim(self):
        from app.collectors.factiva_config import publication_for_document_id

        assert publication_for_document_id("DJDN000020260727ek7r0401i") == ""
        assert publication_for_document_id("") == ""

    def test_known_prefixes_map_to_their_papers(self):
        from app.collectors.factiva_config import publication_for_document_id

        assert publication_for_document_id("J000000020260727em7r0001j") == "wsj"
        assert publication_for_document_id("NYTF000020260726em7q00054") == "nyt"
        assert publication_for_document_id("WP00000020260728em7s0005l") == "wapo"
        assert publication_for_document_id("FTFTA00020260727em7r00063") == "ft"
