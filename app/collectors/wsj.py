"""Wall Street Journal adapter.

VERIFICATION: UNVERIFIED_PENDING_USER_AUTH — feed URLs and access behavior
have not been exercised against a live authorized session from this machine.

Discovery: official public Dow Jones RSS feeds (feeds.content.dowjones.io).
Article bodies are subscriber content: retrieval uses the user's authenticated
persistent browser profile. Access walls are reported as AUTH_REQUIRED, never
bypassed.
"""

from __future__ import annotations

from typing import ClassVar

from app.collectors.base import BaseCollector


class WSJCollector(BaseCollector):
    source_name = "wsj"
    display_name = "Wall Street Journal"
    verification_label = "UNVERIFIED_PENDING_USER_AUTH"
    homepage_url = "https://www.wsj.com/"
    requires_auth_for_articles = True
    rss_feeds: ClassVar[list[tuple[str, str]]] = [
        ("world", "https://feeds.content.dowjones.io/public/rss/RSSWorldNews"),
        ("markets", "https://feeds.content.dowjones.io/public/rss/RSSMarketsMain"),
        ("business", "https://feeds.content.dowjones.io/public/rss/WSJcomUSBusiness"),
        ("technology", "https://feeds.content.dowjones.io/public/rss/RSSWSJD"),
        ("opinion", "https://feeds.content.dowjones.io/public/rss/RSSOpinion"),
    ]
