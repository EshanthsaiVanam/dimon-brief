"""Offline stand-in for the Factiva browser, conforming to FactivaPageSource.

Serves synthetic pages and records every interaction so tests can assert what
the collector actually requested.
"""

from __future__ import annotations


class FixtureFactivaSource:
    DEFAULT_START_URL = "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Index"

    def __init__(
        self,
        start_page: str,
        url_pages: dict[str, str] | None = None,
        section_pages: dict[tuple[str, str], str] | None = None,
        extra_pages: list[str] | None = None,
        start_url: str | None = None,
        url_for_pages: dict[str, str] | None = None,
        extra_tabs: list[tuple[str, str]] | None = None,
        view_all_pages: dict[str, str] | None = None,
        search_results_page: str | None = None,
        search_results_pages: list[str] | None = None,
        article_pages: dict[str, str] | None = None,
        frame_pages: list[tuple[str, str]] | None = None,
    ) -> None:
        self.start_page = start_page
        self.url_pages = url_pages or {}
        self.section_pages = section_pages or {}
        self.extra_pages = list(extra_pages or [])
        self.start_url = start_url or self.DEFAULT_START_URL
        # Optional map of page-key -> URL the browser "landed on", so tests can
        # simulate EZproxy bouncing to a UT login page.
        self.url_for_pages = url_for_pages or {}
        # Additional open tabs/popups as (url, html), simulating Factiva
        # opening in a second window.
        self.extra_tabs = list(extra_tabs or [])
        # publication_key -> HTML shown after clicking that column's View All.
        self.view_all_pages = view_all_pages or {}
        # HTML returned by run_search; None means the form was unusable.
        self.search_results_page = search_results_page
        # One page per search attempt, so a retry can be served a different
        # page than the first try (a slow results page that arrives late).
        # The last entry answers every further attempt.
        self.search_results_pages = list(search_results_pages or [])
        self.searches: list[tuple[str, str, str]] = []
        self.search_notes: list[str] = []
        self.captcha_present = False
        # document id -> HTML with the article popup open; "" simulates a
        # popup that never appeared.
        self.article_pages = article_pages or {}
        self.article_clicks: list[str] = []
        self.article_closes = 0
        # Child frames of the current page as (url, html), simulating a
        # frameset article view.
        self.frame_pages = list(frame_pages or [])
        self.newsstand_restores = 0
        self.view_all_clicks: list[str] = []
        self.view_all_closes = 0
        self.requested_urls: list[str] = []
        self.section_calls: list[tuple[str, str]] = []
        self.date_calls: list[tuple[str, str]] = []
        self._current = start_page
        self._current_url = self.start_url

    @property
    def current_url(self) -> str:
        return self._current_url

    async def page_observations(self):
        """All open pages, mirroring PlaywrightFactivaSource."""
        from app.collectors.factiva_session import PageObservation

        pages = [PageObservation(url=self._current_url, html=self._current, index=0)]
        for index, (url, html) in enumerate(self.extra_tabs, start=1):
            pages.append(PageObservation(url=url, html=html, index=index))
        return pages

    async def focus_factiva_page(self):
        """Select whichever open page shows Factiva, like the real source."""
        from app.collectors.factiva_session import classify_session, select_factiva_page

        observations = await self.page_observations()
        selected = select_factiva_page(observations)
        if selected is not None:
            self._current = selected.html
            self._current_url = selected.url
        return classify_session(observations)

    def _land(self, page: str, requested_url: str) -> str:
        self._current = page
        self._current_url = self.url_for_pages.get(page, requested_url)
        return page

    async def open_start_page(self) -> str:
        self._land(self.start_page, self.start_url)
        await self.focus_factiva_page()  # honor tabs/popups, as the real source does
        return self._current

    async def open_url(self, url: str) -> str:
        self.requested_urls.append(url)
        page = self.url_pages.get(url, "")
        if not page:
            for key, value in self.url_pages.items():
                if key and key in url:
                    page = value
                    break
        return self._land(page or "<html><body>not found</body></html>", url)

    async def select_section(self, publication_key: str, section_label: str) -> str:
        self.section_calls.append((publication_key, section_label))
        page = self.section_pages.get((publication_key, section_label))
        self._current = page if page is not None else self._current
        return self._current

    async def select_date(self, publication_key: str, date_label: str) -> str:
        self.date_calls.append((publication_key, date_label))
        return self._current

    async def open_article(
        self, document_id: str, publication_key: str = "", section: str = ""
    ) -> str:
        self.article_clicks.append(document_id)
        return self.article_pages.get(document_id, "")

    async def close_article(self) -> None:
        self.article_closes += 1

    async def frame_snapshots(self) -> list[tuple[str, str]]:
        """(url, html) of the current page and its frames, like the browser."""
        return [(self._current_url, self._current), *self.frame_pages]

    async def open_view_all(self, publication_key: str) -> str | None:
        self.view_all_clicks.append(publication_key)
        return self.view_all_pages.get(publication_key)

    async def close_view_all(self) -> None:
        self.view_all_closes += 1

    async def run_search(self, query: str, date_range: str = "", sort: str = "") -> str:
        self.searches.append((query, date_range, sort))
        if self.search_results_pages:
            index = min(len(self.searches) - 1, len(self.search_results_pages) - 1)
            page = self.search_results_pages[index] or ""
        else:
            page = self.search_results_page or ""
        self._current = page or self._current
        return page

    async def ensure_newsstand(self) -> str:
        self.newsstand_restores += 1
        self._current = self.start_page
        self._current_url = self.start_url
        return self._current

    async def next_newsstand_page(self) -> str | None:
        if not self.extra_pages:
            return None
        self._current = self.extra_pages.pop(0)
        return self._current
