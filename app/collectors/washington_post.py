"""Washington Post adapter.

VERIFICATION: UNVERIFIED_PENDING_USER_AUTH — feed URLs and access behavior
have not been exercised against a live authorized session from this machine.

Discovery: official public RSS feeds (feeds.washingtonpost.com). Article
bodies are subscriber content: retrieval uses the user's authenticated
persistent browser profile. Access walls are reported as AUTH_REQUIRED,
never bypassed.
"""

from __future__ import annotations

from typing import ClassVar

from app.collectors.base import BaseCollector


class WashingtonPostCollector(BaseCollector):
    source_name = "washington_post"
    display_name = "Washington Post"
    verification_label = "UNVERIFIED_PENDING_USER_AUTH"
    homepage_url = "https://www.washingtonpost.com/"
    requires_auth_for_articles = True
    rss_feeds: ClassVar[list[tuple[str, str]]] = [
        ("politics", "https://feeds.washingtonpost.com/rss/politics"),
        ("business", "https://feeds.washingtonpost.com/rss/business"),
        ("world", "https://feeds.washingtonpost.com/rss/world"),
        ("national", "https://feeds.washingtonpost.com/rss/national"),
        ("opinions", "https://feeds.washingtonpost.com/rss/opinions"),
    ]
