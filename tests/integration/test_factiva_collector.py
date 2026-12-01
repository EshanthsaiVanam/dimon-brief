"""Factiva collector engine against synthetic pages (no live Factiva)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from app.collectors.factiva import (
    FactivaCollector,
    FactivaPublicationCollector,
    dedupe_listings,
)
from app.domain.enums import AuthStatus, ErrorCategory
from app.domain.factiva import FactivaListing
from app.llm.base import LLMProvider, TokenUsage
from tests.conftest import make_claude_settings
from tests.fixtures import factiva_pages as fx
from tests.fixtures.factiva_source import FixtureFactivaSource

NOW = datetime(2026, 7, 27, 6, 0, tzinfo=UTC)


def factiva_settings(**overrides):
    defaults = {
        "ingestion_mode": "factiva_primary",
        "enable_factiva": True,
        "factiva_publications": "wsj,nyt,wapo,ft",
        "factiva_sections": "Front Page,Business & Finance",
        "factiva_page_delay_seconds": 0.0,
        "factiva_use_view_all": False,
        "claude_selection_model": "sonnet",
    }
    defaults.update(overrides)
    return make_claude_settings("claude", **defaults)


class SelectAllProvider(LLMProvider):
    """Selection stub: includes every listing, records the model used."""

    name = "select-all"
    model = "stub"
    supports_batching = True

    def __init__(self, decision: str = "must_include") -> None:
        super().__init__()
        self.decision = decision
        self.models_used: list[str | None] = []
        self.batches: list[int] = []
        self.prompts: list[str] = []

    def model_for(self, task: str) -> str:
        return {"listing_selection": "sonnet"}.get(task, self.model)

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        import re

        self.models_used.append(model)
        self.prompts.append(prompt)
        ids = list(dict.fromkeys(re.findall(r"LISTING_ID: (\w+)", prompt)))
        self.batches.append(len(ids))
        selections = [
            {
                "listing_id": listing_id,
                "decision": self.decision,
                "importance": 0.8,
                "category": "markets",
                "reason": "test",
                "needs_full_text": True,
            }
            for listing_id in ids
        ]
        return json.dumps({"selections": selections}), TokenUsage(10, 5)


def build_source(**overrides) -> FixtureFactivaSource:
    """Newsstand with per-section responses and article pages wired up."""
    section_pages = {
        ("wsj", "Front Page"): fx.newsstand_section_switched(
            "The Wall Street Journal", fx.WSJ_FRONT_LISTINGS, ["Front Page", "Business & Finance"]
        ),
        ("wsj", "Business & Finance"): fx.newsstand_section_switched(
            "The Wall Street Journal",
            fx.WSJ_BUSINESS_LISTINGS,
            ["Front Page", "Business & Finance"],
        ),
        ("nyt", "Front Page"): fx.newsstand_section_switched(
            "The New York Times", fx.NYT_FRONT_LISTINGS, ["Front Page", "Business"]
        ),
        ("nyt", "Business"): fx.newsstand_section_switched(
            "The New York Times", fx.NYT_FRONT_LISTINGS, ["Front Page", "Business"]
        ),
        ("wapo", "Front Page"): fx.newsstand_section_switched(
            "The Washington Post", fx.WAPO_FRONT_LISTINGS, ["Front Page", "Business"]
        ),
        ("wapo", "Business"): fx.newsstand_section_switched(
            "The Washington Post", fx.WAPO_FRONT_LISTINGS, ["Front Page", "Business"]
        ),
        ("ft", "Front Page"): fx.newsstand_section_switched(
            "Financial Times", fx.FT_FRONT_LISTINGS, ["Front Page", "Companies & Markets"]
        ),
        ("ft", "Companies & Markets"): fx.newsstand_section_switched(
            "Financial Times", fx.FT_FRONT_LISTINGS, ["Front Page", "Companies & Markets"]
        ),
    }
    defaults = {
        "start_page": fx.newsstand(),
        "section_pages": section_pages,
        # Any article URL returns a synthetic article page.
        "url_pages": {"/ha/default.aspx": fx.article()},
    }
    defaults.update(overrides)
    return FixtureFactivaSource(**defaults)


def make_engine(source: FixtureFactivaSource, provider=None, **setting_overrides):
    return FactivaCollector(
        settings=factiva_settings(**setting_overrides),
        page_source=source,
        provider=provider,
    )


class TestListingCollection:
    async def test_collects_all_four_publications(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        for key in ("wsj", "nyt", "wapo", "ft"):
            result = await engine.results_for(key)
            assert result.ok, f"{key}: {result.safe_error_message}"
            assert result.articles
        # Canonical source names preserved for the database and briefing.
        assert (await engine.results_for("nyt")).source_name == "ny_times"
        assert (await engine.results_for("wapo")).source_name == "washington_post"
        assert (await engine.results_for("ft")).source_name == "financial_times"

    async def test_engine_runs_once_for_all_publications(self):
        source = build_source()
        engine = make_engine(source, provider=SelectAllProvider())
        for key in ("wsj", "nyt", "wapo", "ft"):
            await engine.results_for(key)
        # The Newsstand's section controls are touched once per (pub, section).
        assert len(source.section_calls) == len(set(source.section_calls))

    async def test_edition_date_selected(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert edition.edition_date is not None
        assert edition.sections_found

    async def test_section_alias_resolution_recorded(self):
        """NYT labels the section "Business"; we asked for "Business & Finance"."""
        source = build_source()
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("nyt")
        assert ("nyt", "Business") in source.section_calls

    async def test_missing_section_reported_not_fatal(self):
        source = build_source(start_page=fx.newsstand_missing_section())
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert "Business & Finance" in edition.sections_missing
        assert result.ok  # Front Page still collected

    async def test_ft_found_on_second_carousel_page(self, monkeypatch: pytest.MonkeyPatch):
        """A title with NO search route is still looked for on the carousel."""
        source = build_source(
            start_page=fx.newsstand(include_ft=False),
            extra_pages=[fx.newsstand_page_two()],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        monkeypatch.setattr(engine, "_search_available", lambda _config: False)
        result = await engine.results_for("ft")
        assert result.ok
        assert result.articles

    async def test_search_collected_title_never_moves_the_carousel(self):
        """Live 2026-09-28: hunting the FT (a search-only title) advanced the
        carousel off the first page, hiding the WSJ/NYT/WaPo columns, and every
        View All click then timed out -- each section kept only 5 rows."""
        source = build_source(
            start_page=fx.newsstand(include_ft=False),
            extra_pages=[fx.newsstand_page_two()],
            search_results_page=fx.search_results(),
        )
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("wsj")
        assert source.extra_pages, "the carousel must not be advanced for a searchable title"

    async def test_view_all_pagination(self):
        section_pages = {
            ("wsj", "Front Page"): fx.newsstand_section_switched(
                "The Wall Street Journal",
                fx.WSJ_FRONT_LISTINGS,
                ["Front Page", "Business & Finance"],
                view_all_href="/np/viewall.aspx?pub=WSJ&section=front",
            ),
        }
        source = build_source(
            section_pages=section_pages,
            url_pages={
                "viewall": fx.view_all(page=1),
                "page=2": fx.view_all(page=2),
                "/ha/default.aspx": fx.article(),
            },
        )
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        await engine.results_for("wsj")
        assert any("viewall" in url for url in source.requested_urls)
        # Pagination followed to the second results page.
        assert any("page=2" in url for url in source.requested_urls)

    async def test_empty_edition_reports_layout_change(self):
        source = build_source(start_page=fx.empty_edition_page(), section_pages={})
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert not result.ok
        assert result.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED


class TestClickRetrieval:
    """Newsstand rows are script triggers: articles open by click, in a popup."""

    WSJ_DOC = "J000000020260727em7r0001j"

    def click_source(self, modal_page: str | None = None, **overrides) -> FixtureFactivaSource:
        pages = {self.WSJ_DOC: modal_page if modal_page is not None else fx.article_modal()}
        defaults = {
            "start_page": fx.live_unlabeled_newsstand(),
            "article_pages": pages,
        }
        defaults.update(overrides)
        return FixtureFactivaSource(**defaults)

    async def test_article_opened_by_click_and_popup_closed(self):
        source = self.click_source()
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        # Every paper's rows are triggers, so others click too; the WSJ row
        # was clicked exactly once and every popup was dismissed.
        assert source.article_clicks.count(self.WSJ_DOC) == 1
        assert source.article_closes == len(source.article_clicks)
        article = result.articles[0]
        assert article.word_count > 120
        assert self.WSJ_DOC in article.extraction_notes
        # A successful click never falls back to navigating the pseudo-href.
        assert not any(self.WSJ_DOC in url for url in source.requested_urls)

    async def test_popup_naming_another_paper_is_dropped(self):
        source = self.click_source(fx.article_modal(source="The New York Times"))
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert not result.ok
        assert result.error_category == ErrorCategory.EXTRACTION_FAILED
        assert source.article_closes == len(source.article_clicks)

    async def test_popup_with_wrong_document_id_is_dropped(self):
        source = self.click_source(fx.article_modal(doc_id="WSJO000020260727ek7r0009z"))
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert not result.ok
        assert result.error_category == ErrorCategory.EXTRACTION_FAILED

    async def test_popup_never_opening_is_reported_not_fatal(self):
        source = self.click_source(modal_page="")  # click lands, popup never fills
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert not result.ok
        assert result.error_category == ErrorCategory.EXTRACTION_FAILED
        # The popup is still dismissed after a failed open.
        assert source.article_closes == len(source.article_clicks)

    async def test_failed_click_falls_back_to_navigation(self):
        """Live regression: failed clicks gave up although the listings held
        real URLs — the same /du/article.aspx shape the FT retrieves through."""
        source = self.click_source(
            modal_page="",  # the popup never opens
            url_pages={"archive.newsarticle": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        assert self.WSJ_DOC in source.article_clicks  # click was tried first
        assert any(self.WSJ_DOC in url for url in source.requested_urls)

    async def test_rejected_click_content_falls_back_to_navigation(self):
        """A popup that opens but parses as junk still gets the URL retry."""
        source = self.click_source(
            modal_page=fx.article_modal_loading(),  # opened, never filled
            url_pages={"archive.newsarticle": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        assert any(self.WSJ_DOC in url for url in source.requested_urls)

    async def test_frameset_article_read_from_frames(self):
        """Live regression: /du/article.aspx can be a frameset whose top
        document parses to 0 words — the article lives in a child frame."""
        source = self.click_source(
            modal_page="",  # click path yields nothing
            url_pages={"archive.newsarticle": fx.article_frameset_shell()},
            frame_pages=[("frame:article", fx.article())],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        assert result.articles[0].word_count > 120

    async def test_fullest_frame_wins_over_first_acceptable_frame(self):
        """A short-but-acceptable pane listed first must not shadow the
        frame that holds the full text (FT lost articles to ~40-word reads)."""
        source = self.click_source(
            modal_page="",
            url_pages={"archive.newsarticle": fx.article_frameset_shell()},
            frame_pages=[
                ("frame:lead", fx.article(paragraphs=2)),
                ("frame:full", fx.article(paragraphs=8)),
            ],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        assert result.articles[0].word_count > 400

    async def test_headline_frame_wins_over_longer_boilerplate_frame(self):
        """M3: a legal/related-content frame longer than the article must not
        win on word count — the frame carrying the listing's headline does."""
        article = fx.article(
            headline="Regional Lender Agrees to Sixteen Billion Dollar Merger", paragraphs=6
        )
        source = self.click_source(
            modal_page="",
            url_pages={"archive.newsarticle": fx.article_frameset_shell()},
            frame_pages=[
                ("frame:terms", fx.article_terms_frame(paragraphs=12)),
                ("frame:article", article),
            ],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        text = result.articles[0].body_text
        assert "Paragraph 6 adds further detail" in text
        assert "Clause" not in text

    async def test_fullest_headline_frame_wins_among_matching_frames(self):
        """Word count still decides among frames that carry the headline."""
        headline = "Regional Lender Agrees to Sixteen Billion Dollar Merger"
        source = self.click_source(
            modal_page="",
            url_pages={"archive.newsarticle": fx.article_frameset_shell()},
            frame_pages=[
                ("frame:terms", fx.article_terms_frame(paragraphs=12)),
                ("frame:lead", fx.article(headline=headline, paragraphs=2)),
                ("frame:full", fx.article(headline=headline, paragraphs=8)),
            ],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        assert "Paragraph 8 adds further detail" in result.articles[0].body_text

    async def test_rejected_frames_say_why(self, caplog):
        """When no frame holds the article, each frame's reason is logged —
        the run used to report only the top document's."""
        import logging

        source = self.click_source(
            modal_page="",
            url_pages={"archive.newsarticle": fx.article_frameset_shell()},
            frame_pages=[("frame:lead", fx.article_lead_only(announced=842))],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        with caplog.at_level(logging.INFO, logger="app.collectors.factiva"):
            await engine.results_for("wsj")
        assert "no frame held the article (too_short (34 words; page announces 842))" in (
            caplog.text
        )

    async def test_newsstand_restored_after_retrieval(self):
        """Live regression: retrieval left the browser on an article page and
        the next publication's collection was lost."""
        source = self.click_source(url_pages={"archive.newsarticle": fx.article()})
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("wsj")
        assert source.newsstand_restores >= 1

    async def test_fallback_navigates_raw_url_but_stores_stripped(self):
        """Retrieval must use the href with its parameters intact; the
        stripped URL stays the stored identity."""
        from app.collectors.factiva_config import get_publication

        source = FixtureFactivaSource(
            start_page=fx.live_unlabeled_newsstand(),
            url_pages={"sessionId=zz": fx.article()},
        )
        engine = make_engine(source)
        listing = FactivaListing(
            publication_key="wsj",
            source_name="wsj",
            headline="Synthetic story about a merger agreement",
            section="Front Page",
            factiva_document_id="WSJO000020260727ek7r0001s",
            factiva_url="https://x.example/du/article.aspx?an=WSJO000020260727ek7r0001s",
            factiva_open_url=(
                "https://x.example/du/article.aspx?an=WSJO000020260727ek7r0001s&sessionId=zz"
            ),
        )
        article = await engine._retrieve_one(get_publication("wsj"), listing)
        assert article is not None
        assert any("sessionId=zz" in url for url in source.requested_urls)
        assert article.url == listing.factiva_url  # stored identity stays stripped

    def test_search_rows_never_click(self):
        """Live regression: FT search rows sent down the click path extracted
        0 — by retrieval time there is no results page left to click on."""
        engine = make_engine(self.click_source())
        listing = FactivaListing(
            publication_key="ft",
            source_name="financial_times",
            headline="Synthetic FT story about markets",
            section="Search",
            factiva_document_id="FTFTA00020260727em7r00063",
            factiva_url="archive.newsarticle.FTFTA00020260727em7r00063",
        )
        assert not engine._opens_by_click(listing)

    def test_view_all_rows_never_click(self):
        engine = make_engine(self.click_source())
        listing = FactivaListing(
            publication_key="wsj",
            source_name="wsj",
            headline="Synthetic WSJ story about markets",
            section="Front Page",
            factiva_document_id=self.WSJ_DOC,
            factiva_url=f"archive.newsarticle.{self.WSJ_DOC}",
            via_view_all=True,
        )
        assert not engine._opens_by_click(listing)

    def test_newsstand_trigger_rows_click(self):
        engine = make_engine(self.click_source())
        listing = FactivaListing(
            publication_key="wsj",
            source_name="wsj",
            headline="Synthetic WSJ story about markets",
            section="Front Page",
            factiva_document_id=self.WSJ_DOC,
            factiva_url=f"archive.newsarticle.{self.WSJ_DOC}",
        )
        assert engine._opens_by_click(listing)

    async def test_navigable_hrefs_still_use_navigation(self):
        """Old-style rows with real /ha/ URLs keep the navigate path (search
        rows depend on it — the one path that has retrieved an article live)."""
        source = build_source()
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok
        assert source.article_clicks == []
        assert any("/ha/default.aspx" in url for url in source.requested_urls)


class TestSectionSwitchGuard:
    def test_duplicate_rows_mean_the_switch_did_not_take(self):
        """Live regression: NYT's Business/Financial Desk 'switch' silently
        served the Front Page rows again and dedupe collapsed the paper to
        five listings."""
        from app.collectors.factiva_parser import ParsedListing

        rows = [
            ParsedListing(headline=f"Story {i}", document_id=f"NYTF00002026072800{i}a")
            for i in range(5)
        ]
        previous = {"Front Page": {row.document_id for row in rows}}
        assert FactivaCollector._section_did_not_switch(rows, previous) == "Front Page"

    def test_fresh_rows_pass(self):
        from app.collectors.factiva_parser import ParsedListing

        rows = [
            ParsedListing(headline=f"Other {i}", document_id=f"NYTF00002026072809{i}z")
            for i in range(5)
        ]
        previous = {"Front Page": {f"NYTF00002026072800{i}a" for i in range(5)}}
        assert FactivaCollector._section_did_not_switch(rows, previous) == ""

    def test_tiny_batches_never_trigger(self):
        from app.collectors.factiva_parser import ParsedListing

        rows = [ParsedListing(headline="One story", document_id="NYTF000020260728001a")]
        previous = {"Front Page": {"NYTF000020260728001a"}}
        assert FactivaCollector._section_did_not_switch(rows, previous) == ""


class TestOpenableIdentityAdoption:
    def _listing(self, doc_id: str, href: str, front_page: bool = False) -> FactivaListing:
        return FactivaListing(
            publication_key="wapo",
            source_name="washington_post",
            headline="Same Story Headline About A Development",
            section="Front Page" if front_page else "Business",
            factiva_document_id=doc_id,
            factiva_url=href,
            factiva_open_url=href,
            front_page=front_page,
        )

    def test_unopenable_copy_adopts_openable_identity(self):
        """Live regression: the kept column copy's pseudo-href could not be
        opened while its View All twin carried a real URL — WaPo lost six of
        eight articles that way."""
        column = self._listing(
            "WP00000020260726em7q0005n",
            "archive.newsarticle.WP00000020260726em7q0005n",
            front_page=True,
        )
        view_all = self._listing(
            "WP00000020260728em7s0005x",
            "https://global-factiva-com.ezproxy.lib.utexas.edu/du/article.aspx/?accessionno=WP00000020260728em7s0005x&cat=a",
        )
        deduped = dedupe_listings([column, view_all])
        assert len(deduped) == 1
        kept = deduped[0]
        assert kept.front_page  # front-page copy still wins placement
        assert kept.factiva_document_id == "WP00000020260728em7s0005x"
        assert "/du/article.aspx" in kept.factiva_open_url

    def test_openable_copy_keeps_its_own_identity(self):
        first = self._listing(
            "WP00000020260728em7s0001a",
            "https://x.example/du/article.aspx/?accessionno=WP00000020260728em7s0001a",
            front_page=True,
        )
        second = self._listing(
            "WP00000020260728em7s0001b",
            "https://x.example/du/article.aspx/?accessionno=WP00000020260728em7s0001b",
        )
        deduped = dedupe_listings([first, second])
        assert deduped[0].factiva_document_id == "WP00000020260728em7s0001a"


class TestDeduplication:
    def test_same_document_id_across_sections(self):
        base = {
            "publication_key": "wsj",
            "source_name": "wsj",
            "headline": "Regional Lender Agrees to Merger",
            "factiva_document_id": "WSJO0001",
        }
        listings = [
            FactivaListing(**base, section="Front Page", front_page=True),
            FactivaListing(**base, section="Business & Finance", front_page=False),
        ]
        deduped = dedupe_listings(listings)
        assert len(deduped) == 1
        assert deduped[0].front_page  # front-page placement wins

    def test_same_publisher_url_different_ids(self):
        listings = [
            FactivaListing(
                publication_key="wsj",
                source_name="wsj",
                headline="A",
                publisher_url="https://www.wsj.com/x?utm_source=rss",
            ),
            FactivaListing(
                publication_key="wsj",
                source_name="wsj",
                headline="A updated",
                publisher_url="https://wsj.com/x",
            ),
        ]
        assert len(dedupe_listings(listings)) == 1

    def test_same_headline_and_date(self):
        from datetime import date

        listings = [
            FactivaListing(
                publication_key="wsj",
                source_name="wsj",
                headline="Fed Holds Rates Steady",
                published_date=date(2026, 7, 27),
            ),
            FactivaListing(
                publication_key="wsj",
                source_name="wsj",
                headline="Fed holds rates steady",
                published_date=date(2026, 7, 27),
            ),
        ]
        assert len(dedupe_listings(listings)) == 1

    def test_different_publications_not_merged(self):
        """Cross-publication grouping belongs to the clustering stage."""
        listings = [
            FactivaListing(
                publication_key="wsj", source_name="wsj", headline="Fed Holds Rates Steady"
            ),
            FactivaListing(
                publication_key="nyt", source_name="ny_times", headline="Fed Holds Rates Steady"
            ),
        ]
        assert len(dedupe_listings(listings)) == 2

    def test_distinct_stories_kept(self):
        listings = [
            FactivaListing(
                publication_key="wsj", source_name="wsj", headline="A", factiva_document_id="D1"
            ),
            FactivaListing(
                publication_key="wsj", source_name="wsj", headline="B", factiva_document_id="D2"
            ),
        ]
        assert len(dedupe_listings(listings)) == 2

    async def test_cross_section_duplicate_removed_in_run(self):
        """The merger story appears in both WSJ sections of the fixture."""
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert edition.listings_after_dedupe < edition.listings_collected


class TestSelectionIntegration:
    async def test_only_selected_listings_are_retrieved(self):
        class OnlyFirstProvider(SelectAllProvider):
            async def _complete_text(
                self, system, prompt, max_tokens, schema_json=None, model=None
            ):
                import re

                ids = list(dict.fromkeys(re.findall(r"LISTING_ID: (\w+)", prompt)))
                self.batches.append(len(ids))
                selections = [
                    {
                        "listing_id": listing_id,
                        "decision": "must_include" if index == 0 else "exclude",
                        "importance": 0.9 if index == 0 else 0.1,
                        "needs_full_text": True,
                    }
                    for index, listing_id in enumerate(ids)
                ]
                return json.dumps({"selections": selections}), TokenUsage(10, 5)

        source = build_source()
        engine = make_engine(source, provider=OnlyFirstProvider())
        result = await engine.results_for("wsj")
        assert len(result.articles) == 1
        # Exactly one WSJ article page opened, though WSJ offered several
        # listings — excluded ones never trigger full-text retrieval.
        wsj_requests = [u for u in source.requested_urls if "an=WSJ" in u]
        assert len(wsj_requests) == 1

    async def test_selection_uses_configured_model(self):
        provider = SelectAllProvider()
        engine = make_engine(build_source(), provider=provider)
        await engine.results_for("wsj")
        assert provider.models_used and all(m == "sonnet" for m in provider.models_used)

    async def test_selection_prompt_has_no_article_bodies(self):
        provider = SelectAllProvider()
        engine = make_engine(build_source(), provider=provider)
        await engine.results_for("wsj")
        joined = " ".join(provider.prompts)
        assert "LISTING_ID" in joined
        assert "Officials said the decision followed" not in joined  # body text

    async def test_batch_size_respected(self):
        provider = SelectAllProvider()
        engine = make_engine(build_source(), provider=provider, factiva_listing_batch_size=2)
        await engine.results_for("wsj")
        assert provider.batches and max(provider.batches) <= 2

    async def test_selection_cap_enforced(self):
        engine = make_engine(
            build_source(),
            provider=SelectAllProvider(),
            factiva_max_selected_articles_per_publication=2,
        )
        result = await engine.results_for("wsj")
        assert len(result.articles) <= 2

    async def test_heuristic_fallback_without_provider(self):
        engine = make_engine(build_source(), provider=None)
        result = await engine.results_for("wsj")
        assert result.ok and result.articles  # front-page-first fallback

    async def test_selection_failure_falls_back(self):
        class BrokenProvider(SelectAllProvider):
            async def _complete_text(self, *a, **k):
                raise RuntimeError("selection exploded")

        engine = make_engine(build_source(), provider=BrokenProvider())
        result = await engine.results_for("wsj")
        assert result.ok and result.articles


class TestAuthAndFailures:
    async def test_login_page_marks_all_publications_auth_required(self):
        source = build_source(start_page=fx.login_page())
        engine = make_engine(source, provider=SelectAllProvider())
        for key in ("wsj", "nyt", "wapo", "ft"):
            result = await engine.results_for(key)
            assert result.auth_status == AuthStatus.AUTH_REQUIRED
            assert result.error_category == ErrorCategory.AUTH_REQUIRED
            assert "auth-init --source factiva" in result.safe_error_message

    async def test_ut_sso_redirect_is_auth_required(self):
        engine = make_engine(build_source(start_page=fx.sso_redirect_page()))
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.AUTH_REQUIRED

    async def test_captcha_stops_without_retrying(self):
        source = build_source(start_page=fx.captcha_page())
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.ACCESS_DENIED
        assert source.requested_urls == []  # no further page requests

    async def test_access_denied_reported(self):
        engine = make_engine(build_source(start_page=fx.access_denied_page()))
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.ACCESS_DENIED

    async def test_changed_dom_reports_layout_change(self):
        engine = make_engine(build_source(start_page=fx.changed_dom_page()))
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED

    async def test_expired_ezproxy_session_redirects_to_ut_sso(self):
        """Direct access bounced to UT sign-in => AUTH_REQUIRED, not a layout bug."""
        page = fx.ut_sso_login_page()
        source = build_source(start_page=page, url_for_pages={page: fx.UT_SSO_URL})
        engine = make_engine(source, provider=SelectAllProvider())
        for key in ("wsj", "nyt", "wapo", "ft"):
            result = await engine.results_for(key)
            assert result.auth_status == AuthStatus.AUTH_REQUIRED
            assert result.error_category == ErrorCategory.AUTH_REQUIRED
            assert "auth-init --source factiva" in result.safe_error_message
        assert source.requested_urls == []  # nothing probed after the bounce

    async def test_landing_on_ut_database_page_is_auth_required(self):
        page = fx.ut_database_page()
        source = build_source(start_page=page, url_for_pages={page: fx.UT_ENTRY_URL})
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.AUTH_REQUIRED

    async def test_factiva_opening_in_a_second_tab_is_used(self):
        """EZproxy may open Factiva in a new tab; collection must follow it."""
        source = build_source(
            start_page="<html><body></body></html>",
            url_for_pages={"<html><body></body></html>": "about:blank"},
            extra_tabs=[(fx.EZPROXY_FACTIVA_HOME_URL, fx.newsstand())],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok
        assert result.articles

    async def test_popup_replacing_original_page(self):
        """Original tab stuck on the UT page, Factiva in the popup: not auth."""
        ut = fx.ut_database_page()
        source = build_source(
            start_page=ut,
            url_for_pages={ut: fx.UT_ENTRY_URL},
            extra_tabs=[(fx.EZPROXY_FACTIVA_HOME_URL, fx.newsstand())],
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        assert result.error_category is None

    async def test_alternate_ezproxy_hostname_accepted(self):
        alt_url = "https://global-factiva-com.ezproxy.lib.utexas.edu/Pages/Index"
        page = fx.newsstand()
        source = build_source(start_page=page, url_for_pages={page: alt_url})
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.ok
        assert result.auth_status == AuthStatus.AUTHENTICATED

    async def test_unfamiliar_factiva_dom_is_layout_not_auth(self):
        """Signed in but the DOM changed => SOURCE_LAYOUT_CHANGED."""
        page = fx.changed_dom_page()
        workspace = "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Workspace"
        source = build_source(start_page=page, url_for_pages={page: workspace})
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED
        assert result.error_category != ErrorCategory.AUTH_REQUIRED
        assert result.auth_status == AuthStatus.AUTHENTICATED  # session is fine

    async def test_factiva_home_without_columns_reports_layout_change(self):
        """/Pages/Index is a valid page, but with no publication columns
        rendered we report a layout problem — never a fake success."""
        page = fx.factiva_home_page()
        source = build_source(start_page=page, url_for_pages={page: fx.EZPROXY_FACTIVA_HOME_URL})
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED
        assert engine.stats.connected  # the session itself was fine

    async def test_missing_publication_column_only_affects_that_title(self):
        source = build_source(start_page=fx.newsstand(include_ft=False))
        engine = make_engine(source, provider=SelectAllProvider())
        assert (await engine.results_for("wsj")).ok
        ft = await engine.results_for("ft")
        assert not ft.ok
        assert ft.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED

    async def test_rejected_article_pages_are_skipped(self):
        source = build_source(url_pages={"/ha/default.aspx": fx.article_truncated()})
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert not result.ok  # every article rejected as a preview
        assert result.error_category == ErrorCategory.EXTRACTION_FAILED


class TestNoCrossPublicationContamination:
    """Live regression: after one paper's View All navigated the page away,
    the next papers could not find their columns and parsed the results page
    that was showing — attributing WSJ articles to NYT and WaPo."""

    class DriftingSource(FixtureFactivaSource):
        """Simulates the browser drifting off the Newsstand: after the first
        section switch, every later switch returns another paper's page."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.switches = 0
            self.drift_page = fx.view_all(page=1)  # WSJ results page

        async def select_section(self, publication_key: str, section_label: str) -> str:
            self.section_calls.append((publication_key, section_label))
            self.switches += 1
            if self.switches > 1:
                return self._land(self.drift_page, "https://x.example/viewall")
            return self._current

    async def test_drifted_page_is_never_parsed_as_this_paper(self):
        source = self.DriftingSource(
            start_page=fx.live_unlabeled_newsstand(),
            url_pages={"archive.newsarticle": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=False)
        nyt = await engine.results_for("nyt")

        # WSJ's results page must not become NYT's listings.
        for article in nyt.articles:
            assert "Treasury Yields" not in article.headline
        edition = next(e for e in engine.stats.editions if e.publication_key == "nyt")
        assert edition.listings_collected == 0 or edition.safe_error

    async def test_papers_do_not_share_identical_listing_counts(self):
        """The live symptom was every paper reporting the same 34->16."""
        source = self.DriftingSource(
            start_page=fx.live_unlabeled_newsstand(),
            url_pages={"archive.newsarticle": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=False)
        for key in ("wsj", "nyt", "wapo"):
            await engine.results_for(key)
        headlines_by_paper = {
            e.publication_key: e.listings_after_dedupe for e in engine.stats.editions
        }
        # The drifted papers collect nothing rather than copying WSJ's page.
        assert headlines_by_paper.get("nyt", 0) == 0
        assert headlines_by_paper.get("wapo", 0) == 0

    async def test_failed_section_switch_skips_rather_than_guesses(self):
        class NoControlSource(FixtureFactivaSource):
            async def select_section(self, publication_key: str, section_label: str) -> str:
                self.section_calls.append((publication_key, section_label))
                return ""  # control not found on the live page

        source = NoControlSource(
            start_page=fx.live_unlabeled_newsstand(),
            url_pages={"archive.newsarticle": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert not result.ok
        edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert "could not be selected" in edition.safe_error
        assert edition.listings_collected == 0


class TestNeverAskForAuthWhileSignedIn:
    """Live regression: WSJ and NYT reported AUTH_REQUIRED and told the user
    to sign in through UT and Duo again — while WaPo and the FT collected
    normally in the same run. The session was fine; one odd page wasn't.

    Sending someone through Duo is expensive and interrupting, so it must
    rest on the Newsstand actually being gone, not on one page's markup.
    """

    class OddPageSource(FixtureFactivaSource):
        """One section switch returns a page carrying a sign-in marker,
        while the Newsstand itself keeps rendering perfectly."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.odd_page = fx._page(
                "Factiva", "<div>Your session has timed out. Please log in.</div>"
            )
            self.switches = 0

        async def select_section(self, publication_key: str, section_label: str) -> str:
            self.section_calls.append((publication_key, section_label))
            self.switches += 1
            if self.switches == 1:
                return self.odd_page
            return await super().select_section(publication_key, section_label)

    async def test_a_stray_signin_page_does_not_declare_the_session_dead(self):
        source = self.OddPageSource(
            start_page=fx.newsstand(),
            section_pages=build_source().section_pages,
            url_pages={"/ha/default.aspx": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        wsj = await engine.results_for("wsj")
        assert wsj.error_category != ErrorCategory.AUTH_REQUIRED
        assert "reauthentication" not in (wsj.safe_error_message or "").lower()
        assert source.newsstand_restores >= 1  # it checked before concluding

    async def test_other_publications_are_unaffected(self):
        source = self.OddPageSource(
            start_page=fx.newsstand(),
            section_pages=build_source().section_pages,
            url_pages={"/ha/default.aspx": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("wsj")
        assert (await engine.results_for("wapo")).ok
        assert engine.stats.safe_error == ""

    async def test_a_genuinely_dead_session_is_still_reported(self):
        """The check must not become a way of never noticing a real expiry."""

        class ExpiredSource(FixtureFactivaSource):
            async def select_section(self, publication_key: str, section_label: str) -> str:
                self.section_calls.append((publication_key, section_label))
                return fx.ut_sso_login_page()

            async def ensure_newsstand(self) -> str:
                self.newsstand_restores += 1
                return fx.ut_sso_login_page()  # the Newsstand is gone too

        source = ExpiredSource(
            start_page=fx.newsstand(),
            url_pages={"/ha/default.aspx": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.AUTH_REQUIRED
        assert "auth-init" in result.safe_error_message

    async def test_access_denied_is_never_second_guessed(self):
        """An entitlement or challenge page stops immediately — the Newsstand
        is not reloaded to argue with it."""

        class DeniedSource(FixtureFactivaSource):
            async def select_section(self, publication_key: str, section_label: str) -> str:
                self.section_calls.append((publication_key, section_label))
                return fx._page("Factiva", "<div>Access denied: not entitled.</div>")

        source = DeniedSource(
            start_page=fx.newsstand(),
            url_pages={"/ha/default.aspx": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        assert result.error_category == ErrorCategory.ACCESS_DENIED
        assert source.newsstand_restores == 0


class TestViewAllBelongsToItsPublication:
    """Live regression, caught by the cross-publication detector: the
    Washington Post's View All click returned the New York Times' results.
    29 NYTF-prefixed documents, same headlines, filed under both papers.

    Where a listing was found is not evidence of whose it is. What the row
    says is.
    """

    def _source(self, view_all_pages) -> FixtureFactivaSource:
        return build_source(
            start_page=fx.newsstand(),
            view_all_pages=view_all_pages,
            url_pages={"/ha/default.aspx": fx.article()},
        )

    async def _collected_headlines(self, engine, key: str) -> str:
        await engine.results_for(key)
        edition = next(e for e in engine.stats.editions if e.publication_key == key)
        return " ".join(edition.document_headlines.values())

    async def test_another_papers_view_all_is_discarded(self):
        source = self._source({"wapo": fx.live_view_all(source="The New York Times")})
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        assert "New York Times Story" not in await self._collected_headlines(engine, "wapo")

    async def test_its_own_view_all_is_kept(self):
        source = self._source({"wapo": fx.live_view_all(source="The Washington Post")})
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        assert "Washington Post Story" in await self._collected_headlines(engine, "wapo")

    async def test_a_mixed_page_keeps_only_rows_naming_this_paper(self):
        """After the obvious foreign rows were dropped, ten more leaked into
        the Post unlabeled — on a page that had already proved it was mixed.
        Once a page names another publication anywhere, silence stops
        counting as belonging here."""
        source = self._source({"wapo": fx.live_view_all_mixed()})
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        headlines = await self._collected_headlines(engine, "wapo")
        assert "Post Reporters Trace" in headlines  # names the Post
        assert "Stockpile Fears" not in headlines  # names the Times
        assert "United Approached Delta" not in headlines  # names nobody

    async def test_rows_naming_nothing_are_still_kept(self):
        """A column is scoped to one paper by construction, so an unlabeled
        row is a row whose source did not render — not a foreign row."""
        engine = make_engine(build_source(), provider=SelectAllProvider())
        assert (await engine.results_for("wsj")).articles

    async def test_no_overlap_after_the_fix(self):
        source = self._source(
            {
                "wapo": fx.live_view_all(source="The New York Times"),
                "nyt": fx.live_view_all(source="The New York Times"),
            }
        )
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        for key in ("wsj", "nyt", "wapo"):
            await engine.results_for(key)
        assert engine.stats.shared_documents() == []


class TestCrossPublicationDetector:
    """A Factiva document id belongs to one article in one publication, so the
    same id under two papers is proof — not a hint — that one paper's
    reporting was read as another's. This is the permanent net under every
    fix for that bug class."""

    async def test_clean_run_reports_no_overlap(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        for key in ("wsj", "nyt", "wapo", "ft"):
            await engine.results_for(key)
        assert engine.stats.shared_documents() == []
        assert all(e.document_ids for e in engine.stats.editions)

    async def test_shared_document_ids_are_detected(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        await engine.results_for("nyt")
        wsj = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        nyt = next(e for e in engine.stats.editions if e.publication_key == "nyt")
        nyt.document_ids = [*nyt.document_ids, wsj.document_ids[0]]

        overlaps = engine.stats.shared_documents()
        assert overlaps == [("wsj", "nyt", 1)]

    async def test_detection_ignores_document_id_case(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        await engine.results_for("nyt")
        wsj = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        nyt = next(e for e in engine.stats.editions if e.publication_key == "nyt")
        nyt.document_ids = [wsj.document_ids[0].lower()]
        assert engine.stats.shared_documents()

    async def test_examples_show_whether_an_overlap_is_real(self):
        """Same headline under both papers = contamination. Different
        headlines under one id = the id is not unique. The report must let
        those be told apart instead of only counting."""
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        await engine.results_for("nyt")
        wsj = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        nyt = next(e for e in engine.stats.editions if e.publication_key == "nyt")
        shared_id = next(iter(wsj.document_headlines))
        nyt.document_headlines[shared_id] = "A Completely Different Headline"
        nyt.document_ids = [*nyt.document_ids, shared_id]

        examples = engine.stats.shared_document_examples("wsj", "nyt")
        assert examples
        document_id, first_headline, second_headline = examples[0]
        assert document_id == shared_id
        assert first_headline != second_headline

    async def test_examples_are_empty_for_unknown_publications(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        assert engine.stats.shared_document_examples("wsj", "nope") == []

    async def test_per_section_counts_recorded(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        wsj = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert wsj.section_counts
        assert sum(wsj.section_counts.values()) == wsj.listings_collected

    async def test_sample_headlines_recorded_for_eyeballing(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        await engine.results_for("wsj")
        wsj = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert wsj.sample_headlines
        assert len(wsj.sample_headlines) <= 5


# The search screen's own shell, rendered before any result row arrives.
EMPTY_RESULTS_PAGE = (
    "<html><body><div id='headlineFrame'><div class='resultsHeader'></div></div></body></html>"
)


class TestFinancialTimesBySearch:
    """The FT has no Newsstand column on this account, so it is collected
    with a source-restricted Search Builder query."""

    def _source(self, **overrides) -> FixtureFactivaSource:
        defaults = {
            "start_page": fx.newsstand(include_ft=False),
            "url_pages": {"/ha/default.aspx": fx.article()},
            "search_results_page": fx.search_results(),
        }
        defaults.update(overrides)
        return build_source(**defaults)

    async def test_search_runs_when_the_column_is_absent(self):
        source = self._source()
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert result.ok, result.safe_error_message
        assert result.articles
        assert source.searches, "the FT must be collected by search"
        query, date_range, sort = source.searches[0]
        assert query == "rst=ftfta or rst=ftcom"
        assert date_range == "In the last day"
        assert sort == "Most recent first"

    async def test_newsstand_papers_still_use_their_columns(self):
        source = self._source()
        engine = make_engine(source, provider=SelectAllProvider())
        assert (await engine.results_for("wsj")).ok
        await engine.results_for("ft")
        assert len(source.searches) == 1  # WSJ never searched

    async def test_report_shows_the_search_route(self):
        engine = make_engine(self._source(), provider=SelectAllProvider())
        await engine.results_for("ft")
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert edition.collection_method == "search"
        assert edition.search_query == "rst=ftfta or rst=ftcom"
        assert edition.listings_after_dedupe == 3

    async def test_other_papers_in_the_results_are_never_credited_to_the_ft(self):
        source = self._source(search_results_page=fx.search_results_mixed())
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        headlines = " ".join(a.headline for a in result.articles)
        assert "Regional Lender" not in headlines  # WSJ story
        assert "Senate Advances" not in headlines  # NYT story
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert edition.listings_after_dedupe == 3

    async def test_sources_outside_the_four_titles_are_not_credited_to_the_ft(self):
        """If the source restriction silently fails, the page fills with
        newswires and sister titles this app does not collect. Those rows are
        unrecognized, not "clean" — they must never become FT articles."""
        source = self._source(search_results_page=fx.search_results_unrestricted())
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        headlines = " ".join(a.headline for a in result.articles)
        for foreign in ("Treasury Auction", "Barron's Roundtable", "Markets Wrap"):
            assert foreign not in headlines
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert edition.listings_after_dedupe == 1
        assert "not attributable" in edition.safe_error

    async def test_search_notes_are_reported(self):
        """A restriction that did not apply (e.g. the date range) widens the
        search silently; the report must say so."""

        class NotingSource(FixtureFactivaSource):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                self.search_notes = ["date range 'In the last day' could not be applied"]

        source = NotingSource(
            start_page=fx.newsstand(include_ft=False),
            url_pages={"/ha/default.aspx": fx.article()},
            search_results_page=fx.search_results(),
        )
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("ft")
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert "date range" in edition.safe_error

    async def test_live_shaped_results_page_is_read_correctly(self):
        """The live page wraps enHeadline rows in a navigation menu whose
        entries are long enough to pass a length-based headline test."""
        source = self._source(search_results_page=fx.live_search_results())
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert result.ok, result.safe_error_message
        headlines = " ".join(a.headline for a in result.articles)
        assert "Market Data Charts" not in headlines  # menu entry
        assert "Treasury Auction" not in headlines  # a newswire, not the FT
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert edition.listings_after_dedupe == 2

    async def test_bot_challenge_standing_in_for_results_stops_the_source(self):
        """A challenge is never retried and never satisfied — we stop."""

        class ChallengedSource(FixtureFactivaSource):
            async def run_search(self, query, date_range="", sort=""):
                self.searches.append((query, date_range, sort))
                self.captcha_present = True
                return "<html><body><div id='rc-anchor'></div></body></html>"

        source = ChallengedSource(
            start_page=fx.newsstand(include_ft=False),
            url_pages={"/ha/default.aspx": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert not result.ok
        assert result.error_category == ErrorCategory.ACCESS_DENIED
        assert len(source.searches) == 1  # attempted once, never retried

    async def test_bot_widget_alongside_real_results_is_not_treated_as_blocking(self):
        """Factiva scores search traffic invisibly; results that arrive are
        still results."""

        class ScoredSource(FixtureFactivaSource):
            async def run_search(self, query, date_range="", sort=""):
                self.searches.append((query, date_range, sort))
                self.captcha_present = True
                return fx.live_search_results()

        source = ScoredSource(
            start_page=fx.newsstand(include_ft=False),
            url_pages={"/ha/default.aspx": fx.article()},
        )
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert result.ok, result.safe_error_message
        assert result.articles

    async def test_a_results_page_with_no_rows_is_searched_once_more(self):
        """Live incident 2026-08-07: the search settled on its own shell
        before any row rendered, so the FT was lost for the day while a
        second look would have found 60 rows. An empty page earns one
        retry — an empty page is not an answer."""
        source = self._source(search_results_pages=[EMPTY_RESULTS_PAGE, fx.search_results()])
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert result.ok, result.safe_error_message
        assert result.articles
        assert len(source.searches) == 2

    async def test_the_retry_is_bounded_and_the_reason_is_reported(self):
        source = self._source(search_results_pages=[EMPTY_RESULTS_PAGE])
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert not result.ok
        assert result.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED
        assert len(source.searches) == 2  # tried twice, then stopped
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert "no result rows" in edition.safe_error
        assert "named its publication" not in edition.safe_error

    async def test_a_populated_results_page_is_never_searched_twice(self):
        source = self._source()
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("ft")
        assert len(source.searches) == 1

    async def test_rows_that_fail_attribution_are_not_retried(self):
        """The page answered; its rows just could not be credited. Running
        the same query again would return the same unattributable rows."""
        source = self._source(search_results_page=fx.search_results_unattributed())
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("ft")
        assert len(source.searches) == 1

    async def test_unattributable_results_are_refused(self):
        source = self._source(search_results_page=fx.search_results_unattributed())
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert not result.ok
        assert not result.articles
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert "named its publication" in edition.safe_error

    async def test_unusable_search_form_reports_layout_change(self):
        source = self._source(search_results_page="")
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert not result.ok
        assert result.error_category == ErrorCategory.SOURCE_LAYOUT_CHANGED
        assert result.auth_status == AuthStatus.AUTHENTICATED

    async def test_newsstand_is_restored_after_searching(self):
        """A results page left on screen would become the next paper's
        listings — the contamination bug, by another route."""
        source = self._source()
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("ft")
        assert source.newsstand_restores >= 1

    async def test_a_column_is_preferred_when_the_ft_does_appear(self):
        source = self._source(start_page=fx.newsstand(include_ft=True))
        engine = make_engine(source, provider=SelectAllProvider())
        result = await engine.results_for("ft")
        assert result.ok
        assert not source.searches
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert edition.collection_method == "newsstand"

    async def test_search_failure_does_not_affect_other_publications(self):
        class ExplodingSearch(FixtureFactivaSource):
            async def run_search(self, query, date_range="", sort=""):
                raise RuntimeError("search page crashed")

        source = ExplodingSearch(
            start_page=fx.newsstand(include_ft=False),
            url_pages={"/ha/default.aspx": fx.article()},
            section_pages=build_source().section_pages,
        )
        engine = make_engine(source, provider=SelectAllProvider())
        assert (await engine.results_for("wsj")).ok
        assert not (await engine.results_for("ft")).ok


class TestClickBasedViewAll:
    """The live View All is a JS control: it must be clicked, and the full
    section list read from the resulting page, then closed."""

    def _source(self, **overrides) -> FixtureFactivaSource:
        defaults = {
            "start_page": fx.live_unlabeled_newsstand(),
            "section_pages": {},
            # View All rows carry real /ha/ URLs and navigate; the column's
            # own row is a trigger and opens by click into the popup.
            "url_pages": {"/ha/default.aspx": fx.article()},
            "article_pages": {"J000000020260727em7r0001j": fx.article_modal()},
            "view_all_pages": {
                "wsj": fx.view_all(page=1),
                "nyt": fx.view_all(page=1),
                "wapo": fx.view_all(page=1),
            },
        }
        defaults.update(overrides)
        return FixtureFactivaSource(**defaults)

    async def test_click_view_all_expands_listings(self):
        source = self._source()
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        result = await engine.results_for("wsj")
        assert result.ok
        assert "wsj" in source.view_all_clicks
        edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        # More listings than the column's own single headline.
        assert edition.listings_after_dedupe > 1

    async def test_view_all_rows_are_marked_to_open_by_url(self):
        """Live 2026-09-28: a View All headline cannot be clicked open (no
        popup on that page); every one waited 20s for nothing before its URL
        opened it. They are marked at collection and go straight to the URL."""
        source = self._source(
            view_all_pages={"wsj": fx.live_view_all("The Wall Street Journal", count=3)}
        )
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        from app.collectors.factiva_config import get_publication

        listings = await engine._collect_view_all_by_click(
            get_publication("wsj"), "Front Page", None
        )
        assert listings
        assert all(listing.via_view_all for listing in listings)
        assert not any(engine._opens_by_click(listing) for listing in listings)

    async def test_view_all_always_closed_after_reading(self):
        source = self._source()
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        for key in ("wsj", "nyt", "wapo"):
            await engine.results_for(key)
        assert source.view_all_closes == len(source.view_all_clicks)

    async def test_view_all_closed_even_when_page_is_blocking(self):
        source = self._source(view_all_pages={"wsj": fx.captcha_page()})
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        result = await engine.results_for("wsj")
        # A challenge on the View All page still stops that source...
        assert not result.ok
        assert result.error_category == ErrorCategory.ACCESS_DENIED
        # ...and the Newsstand is restored after every click attempt, so the
        # next publication never inherits a results page.
        assert source.view_all_closes == len(source.view_all_clicks)

    async def test_no_click_when_view_all_disabled(self):
        source = self._source()
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=False)
        await engine.results_for("wsj")
        assert source.view_all_clicks == []


class TestJavascriptViewAllRegression:
    """Live-page regression: the JS "View All" control aborted navigation and
    the crashed papers vanished from the run report."""

    def _live_source(self) -> FixtureFactivaSource:
        return build_source(
            start_page=fx.live_unlabeled_newsstand(),
            section_pages={},  # selects are JS-driven; page HTML stays put
            # Trigger rows open by click into the popup, never by URL.
            article_pages={
                "J000000020260727em7r0001j": fx.article_modal(),
                "NYTF000020260726ek7r0101a": fx.article_modal(
                    headline="Central Bank Keeps Rates Unchanged Amid Mixed Signals",
                    doc_id="NYTF000020260726ek7r0101a",
                    source="The New York Times",
                ),
            },
        )

    async def test_collection_survives_js_view_all(self):
        engine = make_engine(
            self._live_source(), provider=SelectAllProvider(), factiva_use_view_all=True
        )
        result = await engine.results_for("wsj")
        assert result.ok, result.safe_error_message
        assert result.articles

    async def test_no_javascript_url_is_ever_requested(self):
        source = self._live_source()
        engine = make_engine(source, provider=SelectAllProvider(), factiva_use_view_all=True)
        for key in ("wsj", "nyt", "wapo"):
            await engine.results_for(key)
        assert all("javascript" not in url.lower() for url in source.requested_urls)

    async def test_crashed_publication_still_appears_in_stats(self, monkeypatch):
        engine = make_engine(self._live_source(), provider=SelectAllProvider())

        original = engine._collect_listings

        async def explode(config, *args, **kwargs):
            if config.key == "wsj":
                raise RuntimeError("synthetic mid-collection failure")
            return await original(config, *args, **kwargs)

        monkeypatch.setattr(engine, "_collect_listings", explode)
        result = await engine.results_for("wsj")
        assert not result.ok
        # The paper must not vanish from the run report.
        edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert edition.safe_error
        # And the others still completed and are reported.
        assert (await engine.results_for("nyt")).ok
        assert any(e.publication_key == "nyt" for e in engine.stats.editions)


class TestDryRunAndLimit:
    async def test_dry_run_retrieves_no_article_text(self):
        source = build_source()
        engine = FactivaCollector(
            settings=factiva_settings(),
            page_source=source,
            provider=SelectAllProvider(),
            dry_run=True,
        )
        result = await engine.results_for("wsj")
        assert result.articles == []
        assert "Dry run" in result.safe_error_message
        assert not [u for u in source.requested_urls if "an=" in u]
        edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
        assert edition.listings_after_dedupe > 0
        assert edition.articles_selected > 0

    async def test_limit_caps_full_text_retrieval(self):
        source = build_source()
        engine = FactivaCollector(
            settings=factiva_settings(),
            page_source=source,
            provider=SelectAllProvider(),
            limit_per_publication=1,
        )
        result = await engine.results_for("wsj")
        assert len(result.articles) == 1


class TestPublicationViews:
    async def test_view_delegates_to_shared_engine(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        view = FactivaPublicationCollector(engine, "wsj")
        assert view.source_name == "wsj"
        assert "via Factiva" in view.display_name
        result = await view.collect(NOW, limit=30)
        assert result.ok and result.articles

    async def test_view_respects_limit(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        view = FactivaPublicationCollector(engine, "wsj")
        result = await view.collect(NOW, limit=1)
        assert len(result.articles) == 1

    async def test_article_fields_populated(self):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        result = await engine.results_for("wsj")
        article = result.articles[0]
        assert article.source_name == "wsj"
        assert article.body_text and article.content_hash
        assert article.word_count > 100
        assert article.discovery_method == "factiva"
        assert article.extraction_notes.startswith("factiva:")
        assert 0 < article.prominence_score <= 1.0

    @pytest.mark.parametrize("key", ["wsj", "nyt", "wapo", "ft"])
    async def test_every_publication_view_constructs(self, key):
        engine = make_engine(build_source(), provider=SelectAllProvider())
        view = FactivaPublicationCollector(engine, key)
        assert view.verification_label == "VERIFIED"


class TestSearchBriefsSkipped:
    """Live 2026-09-28: dozens of the FT's search rows are 23-48-word
    briefs. Triage picked some, and extraction then rejected each as
    too_short -- 4 of 9 FT picks lost. Rows announcing fewer words than an
    article needs are dropped before the cap and triage."""

    def test_row_word_count_is_parsed(self):
        from app.collectors.factiva_config import attribution_sources
        from app.collectors.factiva_parser import extract_listings

        brief = fx._search_row(
            "Nubank Courts Monzo in a Push Into British Banking",
            "FTFT000020260727ek7r0309z",
            "Financial Times",
            words=38,
        )
        # Among other rows: each row's count must be its own, not a neighbour's.
        rows = extract_listings(
            fx.search_results(fx.FT_SEARCH_ROWS + brief),
            base_url="https://global-factiva-com.ezproxy.lib.utexas.edu/sb/",
            sources=attribution_sources(),
        )
        counts = {row.document_id: row.word_count for row in rows}
        assert counts["FTFT000020260727ek7r0309z"] == 38
        assert counts["FTFT000020260727ek7r0301f"] == 812

    async def test_briefs_never_reach_selection(self):
        rows = fx.FT_SEARCH_ROWS + fx._search_row(
            "Nubank Courts Monzo in a Push Into British Banking",
            "FTFT000020260727ek7r0309z",
            "Financial Times",
            words=38,
        )
        # Live shape: no FT column, so the FT is collected by search.
        source = build_source(
            start_page=fx.newsstand(include_ft=False),
            search_results_page=fx.search_results(rows),
        )
        engine = make_engine(source, provider=SelectAllProvider())
        await engine.results_for("ft")
        edition = next(e for e in engine.stats.editions if e.publication_key == "ft")
        assert edition.listings_collected == 3, "the 38-word brief must not be collected"


class TestSectionHeadingsAreNotHeadlines:
    """Live 2026-09-28: the section label "Business & Finance" (and
    "Worldwide") was read as a WSJ headline. Triage picked it, and one of
    the WSJ's ten article slots opened nothing."""

    async def test_a_row_titled_like_a_section_is_dropped(self):
        junk = fx._listing("Business & Finance", "J000000020260727ek7r0999z") + fx._listing(
            "Worldwide", "J000000020260727ek7r0998z"
        )

        def with_front(listings: str):
            source = build_source()
            source.section_pages[("wsj", "Front Page")] = fx.newsstand_section_switched(
                "The Wall Street Journal", listings, ["Front Page", "Business & Finance"]
            )
            return source

        clean = with_front(fx.WSJ_FRONT_LISTINGS)
        dirty = with_front(fx.WSJ_FRONT_LISTINGS + junk)

        async def collected(source) -> tuple[int, list[str]]:
            engine = make_engine(source, provider=SelectAllProvider())
            await engine.results_for("wsj")
            edition = next(e for e in engine.stats.editions if e.publication_key == "wsj")
            return edition.listings_collected, edition.sample_headlines

        clean_count, _ = await collected(clean)
        dirty_count, headlines = await collected(dirty)
        assert dirty_count == clean_count
        assert "Business & Finance" not in headlines
