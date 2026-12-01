"""New York Times adapter.

VERIFICATION: UNVERIFIED_PENDING_USER_AUTH — feed URLs and access behavior
have not been exercised against a live authorized session from this machine.

Discovery: official public RSS feeds (rss.nytimes.com — provided by the Times
for personal, non-commercial use). Article bodies are subscriber content:
retrieval uses the user's authenticated persistent browser profile. Access
walls are reported as AUTH_REQUIRED, never bypassed.
"""

from __future__ import annotations

from typing import ClassVar

from app.collectors.base import BaseCollector


class NYTimesCollector(BaseCollector):
    source_name = "ny_times"
    display_name = "New York Times"
    verification_label = "UNVERIFIED_PENDING_USER_AUTH"
    homepage_url = "https://www.nytimes.com/"
    requires_auth_for_articles = True
    rss_feeds: ClassVar[list[tuple[str, str]]] = [
        ("top", "https://rss.nytimes.com/services/xml/rss/nyt/HomePage.xml"),
        ("business", "https://rss.nytimes.com/services/xml/rss/nyt/Business.xml"),
        ("economy", "https://rss.nytimes.com/services/xml/rss/nyt/Economy.xml"),
        ("politics", "https://rss.nytimes.com/services/xml/rss/nyt/Politics.xml"),
        ("world", "https://rss.nytimes.com/services/xml/rss/nyt/World.xml"),
        ("technology", "https://rss.nytimes.com/services/xml/rss/nyt/Technology.xml"),
    ]
