"""Sanitized DOM probe used to adapt selectors to the live Factiva UI."""

from __future__ import annotations

from app.collectors.factiva_probe import DomOutline, format_outline, summarize_dom
from tests.fixtures import factiva_pages as fx

SPA_PAGE = """<!DOCTYPE html><html><head><title>Factiva</title></head><body>
  <nav role="navigation" aria-label="Primary"><a href="/Pages/Search">Search</a></nav>
  <main role="main" id="app-root">
    <h2>Newsstand</h2>
    <div role="listbox" aria-label="Publications" data-testid="pub-list">
      <div role="option" data-qa="pub-wsj">The Wall Street Journal</div>
      <div role="option" data-qa="pub-nyt">The New York Times</div>
    </div>
    <button aria-label="Choose section">Front Page</button>
    <a href="/Pages/Article?an=WSJO000020260727ek7r0001s">Fed Holds Rates Steady</a>
    <p>Officials said the decision followed several weeks of internal review,
       and analysts described the outcome as consistent with prior guidance.</p>
  </main>
</body></html>"""


class TestOutlineContent:
    def test_captures_structure(self):
        outline = summarize_dom(
            SPA_PAGE, "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Index"
        )
        assert outline.title == "Factiva"
        assert outline.element_counts.get("a", 0) >= 2
        assert any("Newsstand" in h for h in outline.headings)

    def test_captures_accessible_labels_and_roles(self):
        outline = summarize_dom(SPA_PAGE)
        landmarks = " ".join(outline.landmarks)
        assert "role=listbox" in landmarks
        assert "aria-label=Publications" in landmarks
        assert "data-testid=pub-list" in landmarks

    def test_captures_buttons_with_labels(self):
        outline = summarize_dom(SPA_PAGE)
        joined = " ".join(outline.buttons)
        assert "Front Page" in joined or "Choose section" in joined

    def test_reports_where_publication_names_live(self):
        outline = summarize_dom(SPA_PAGE)
        joined = " ".join(outline.publication_mentions)
        assert "wall street journal" in joined
        assert "data-qa=pub-wsj" in joined  # the element shape we need

    def test_link_samples_show_paths_not_full_urls(self):
        outline = summarize_dom(SPA_PAGE)
        joined = " ".join(outline.link_samples)
        assert "/Pages/Article" in joined
        assert "Fed Holds Rates Steady" in joined

    def test_classic_newsstand_selects_captured(self):
        outline = summarize_dom(fx.newsstand())
        joined = " ".join(outline.selects)
        assert "Front Page" in joined
        assert "options:" in joined


class TestSanitization:
    def test_article_prose_is_never_captured(self):
        """Paragraph bodies must not appear anywhere in the outline."""
        outline = summarize_dom(SPA_PAGE)
        report = format_outline(outline)
        assert "Officials said the decision followed" not in report
        assert "analysts described the outcome" not in report

    def test_url_is_sanitized(self):
        outline = summarize_dom(
            SPA_PAGE,
            "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Index?sessionId=SECRET",
        )
        assert "SECRET" not in outline.url
        assert "SECRET" not in format_outline(outline)

    def test_long_labels_truncated(self):
        html = f"<html><body><h1>{'x' * 500}</h1></body></html>"
        outline = summarize_dom(html)
        assert all(len(h) < 200 for h in outline.headings)

    def test_article_page_prose_excluded(self):
        outline = summarize_dom(fx.article())
        report = format_outline(outline)
        assert "Officials said the decision followed" not in report
        # But the page shape is still described.
        assert "p=" in report or "Element counts" in report


class TestFormControls:
    """Search Builder needs input names to be drivable (FT by search)."""

    SEARCH_PAGE = """<html><head><title>Factiva</title></head><body>
      <form id="PageBaseForm" action="/sb/default.aspx" method="post">
        <label for="ftx">Free Text</label>
        <input id="ftx" name="ftx" type="text" placeholder="Enter search terms">
        <input id="scSearch" name="scSearch" type="text" placeholder="Source">
        <input type="hidden" name="__VIEWSTATE" value="secretstate">
        <select id="dr" name="dr"><option>In the last day</option></select>
        <input type="submit" name="btnSearch" value="Search">
      </form></body></html>"""

    def test_inputs_reported_with_identifiers(self):
        outline = summarize_dom(self.SEARCH_PAGE)
        joined = " ".join(outline.form_inputs)
        assert "name=ftx" in joined
        assert "name=scSearch" in joined
        assert "placeholder='Enter search terms'" in joined
        assert "label='Free Text'" in joined

    def test_hidden_inputs_and_their_values_excluded(self):
        outline = summarize_dom(self.SEARCH_PAGE)
        report = format_outline(outline)
        assert "__VIEWSTATE" not in report
        assert "secretstate" not in report

    def test_forms_reported(self):
        outline = summarize_dom(self.SEARCH_PAGE)
        joined = " ".join(outline.forms)
        assert "id=PageBaseForm" in joined
        assert "action=/sb/default.aspx" in joined

    def test_input_values_are_not_captured(self):
        html = '<html><body><input name="q" type="text" value="private text"></body></html>'
        assert "private text" not in format_outline(summarize_dom(html))


class TestListingRows:
    """Attribution reads the smallest block holding one headline; the probe
    must show where the source name actually sits relative to that."""

    def test_reports_the_depth_at_which_a_row_names_its_publication(self):
        outline = summarize_dom(fx.search_results())
        assert outline.listing_rows
        joined = "\n".join(outline.listing_rows)
        assert "names publication: ft" in joined
        assert "other headline links:" in joined

    def test_reports_when_no_row_names_a_publication(self):
        outline = summarize_dom(fx.search_results_unattributed())
        joined = "\n".join(outline.listing_rows)
        assert "names publication: none" in joined

    def test_row_text_is_never_printed(self):
        report = format_outline(summarize_dom(fx.search_results()))
        assert "Listing rows" in report
        assert "812 words" not in report  # row metadata stays out of the outline

    def test_pages_without_listings_do_not_crash(self):
        assert summarize_dom(SPA_PAGE).listing_rows is not None


class TestBodyCandidates:
    """Extraction returns 0 words from the live article view. The probe must
    show where a body sits without reproducing any of it."""

    def test_reports_container_shape_and_size(self):
        outline = summarize_dom(fx.article())
        joined = "\n".join(outline.body_candidates)
        assert "paragraphs:" in joined
        assert "characters:" in joined
        assert "articleContent" in joined

    def test_never_prints_the_body_text(self):
        report = format_outline(summarize_dom(fx.article()))
        assert "Officials said the decision followed" not in report
        assert "Body candidates" in report

    def test_small_containers_are_ignored(self):
        outline = summarize_dom("<html><body><div>short</div></body></html>")
        assert outline.body_candidates == []


class TestFormatting:
    def test_report_has_the_sections_we_need(self):
        report = format_outline(summarize_dom(SPA_PAGE, "https://x.example/Pages/Index"))
        for heading in (
            "URL (sanitized)",
            "Element counts",
            "Headings",
            "Select controls",
            "Buttons / tabs",
            "Landmarks & aria-labels",
            "Publication-name mentions",
            "Link samples",
        ):
            assert heading in report

    def test_empty_page_does_not_crash(self):
        report = format_outline(summarize_dom("", ""))
        assert "(none)" in report

    def test_frame_locations_rendered(self):
        outline = DomOutline(url="host/path", frame_count=2, frame_locations=["a/b", "c/d"])
        report = format_outline(outline)
        assert "Frames: 2" in report
        assert "frame: a/b" in report
