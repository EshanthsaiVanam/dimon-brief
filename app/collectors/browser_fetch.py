"""Playwright fetcher using the user's persistent authenticated profile.

This is the ONLY component that touches the browser profile. It renders pages
exactly as the signed-in user would see them. It never solves challenges,
never injects credentials, and never exports cookies or storage — pages are
returned as HTML strings only.
"""

from __future__ import annotations

import contextlib
import logging
from datetime import UTC, datetime
from typing import Any

from app.collectors.base import FetchResult
from app.config import get_settings

logger = logging.getLogger(__name__)


class BrowserFetcher:
    """Async context-managed fetcher over a persistent Chromium profile."""

    def __init__(self, headless: bool | None = None) -> None:
        settings = get_settings()
        self.profile_dir = settings.resolve(settings.browser_profile_dir)
        self.headless = settings.headless_after_initial_auth if headless is None else headless
        self._playwright: Any = None
        self._context: Any = None

    async def __aenter__(self) -> BrowserFetcher:
        from playwright.async_api import async_playwright

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        self._playwright = await async_playwright().start()
        self._context = await self._playwright.chromium.launch_persistent_context(
            user_data_dir=str(self.profile_dir),
            headless=self.headless,
            viewport={"width": 1366, "height": 900},
        )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._context is not None:
            await self._context.close()
        if self._playwright is not None:
            await self._playwright.stop()
        self._context = None
        self._playwright = None

    async def fetch(self, url: str) -> FetchResult:
        if self._context is None:
            raise RuntimeError("BrowserFetcher must be used as an async context manager")
        page = await self._context.new_page()
        try:
            response = await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            # Some pages never go idle; DOM content is enough.
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("networkidle", timeout=8_000)
            html = await page.content()
            status = response.status if response is not None else 0
            final_url = page.url
        finally:
            await page.close()
        return FetchResult(
            url=url,
            final_url=final_url,
            status_code=status,
            html=html,
            fetched_at=datetime.now(UTC),
        )
