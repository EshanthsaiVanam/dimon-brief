"""New York Post adapter.

VERIFICATION: VERIFIED — live-proven in production runs (2026-07-28/29):
RSS discovery, Claude listing triage, and article retrieval all exercised
daily from this machine.

Discovery: official public RSS feeds (nypost.com/feed). Most NY Post content
is freely accessible; article retrieval defaults to plain HTTP and only falls
back to the authenticated browser profile if an access wall is detected.
"""

from __future__ import annotations

from typing import ClassVar

from app.collectors.base import BaseCollector


class NYPostCollector(BaseCollector):
    source_name = "ny_post"
    display_name = "New York Post"
    verification_label = "VERIFIED"
    homepage_url = "https://nypost.com/"
    requires_auth_for_articles = False
    rss_feeds: ClassVar[list[tuple[str, str]]] = [
        ("top", "https://nypost.com/feed/"),
        ("business", "https://nypost.com/business/feed/"),
        ("us-news", "https://nypost.com/us-news/feed/"),
        ("world-news", "https://nypost.com/world-news/feed/"),
        ("opinion", "https://nypost.com/opinion/feed/"),
    ]
