"""Financial Times adapter.

VERIFICATION: UNVERIFIED_PENDING_USER_AUTH — feed availability and access
behavior have not been exercised against a live authorized session from this
machine.

Discovery: the FT's public RSS endpoints where available; if feeds are
unavailable the adapter reports SOURCE_LAYOUT_CHANGED rather than scraping
aggressively. Article bodies are subscriber content: retrieval uses the user's
authenticated persistent browser profile (or, if the user has institutional
access via UT, the session established through auth-init). Access walls are
reported as AUTH_REQUIRED, never bypassed. FT terms restrict automated
collection tightly — see docs/publisher-compliance.md; the manual-import
fallback (data/manual-import/) is the recommended alternative if automated
access proves restricted.
"""

from __future__ import annotations

from typing import ClassVar

from app.collectors.base import BaseCollector


class FinancialTimesCollector(BaseCollector):
    source_name = "financial_times"
    display_name = "Financial Times"
    verification_label = "UNVERIFIED_PENDING_USER_AUTH"
    homepage_url = "https://www.ft.com/"
    requires_auth_for_articles = True
    rss_feeds: ClassVar[list[tuple[str, str]]] = [
        ("home", "https://www.ft.com/rss/home"),
        ("world", "https://www.ft.com/world?format=rss"),
        ("markets", "https://www.ft.com/markets?format=rss"),
        ("companies", "https://www.ft.com/companies?format=rss"),
    ]
