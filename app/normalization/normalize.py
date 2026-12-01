"""Deterministic normalization utilities: URLs, headlines, hashing, reading time."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

# Query parameters that never identify content (tracking/analytics).
_TRACKING_PARAMS = {
    "utm_source",
    "utm_medium",
    "utm_campaign",
    "utm_term",
    "utm_content",
    "utm_id",
    "gclid",
    "fbclid",
    "msclkid",
    "mc_cid",
    "mc_eid",
    "smid",
    "smtyp",
    "ito",
    "cmpid",
    "icid",
    "ref",
    "referringsource",
    "mod",
    "sref",
    "st",
    "ns_campaign",
    "partner",
    "emc",
    "share_type",
    "taid",
    "outputtype",
}

_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "but",
        "by",
        "for",
        "from",
        "has",
        "have",
        "in",
        "is",
        "it",
        "its",
        "of",
        "on",
        "or",
        "that",
        "the",
        "this",
        "to",
        "was",
        "were",
        "will",
        "with",
        "after",
        "amid",
        "over",
        "under",
        "new",
        "says",
        "said",
        "say",
    ]
)


def normalize_url(url: str) -> str:
    """Canonicalize a URL: lowercase host, strip tracking params, fragments,
    trailing slashes, and mobile/AMP subdomain variants."""
    url = url.strip()
    if not url:
        return ""
    parsed = urlparse(url)
    scheme = "https" if parsed.scheme in ("http", "https", "") else parsed.scheme
    host = parsed.netloc.lower()
    for prefix in ("www.", "m.", "amp.", "mobile."):
        if host.startswith(prefix):
            host = host[len(prefix) :]
            break
    path = re.sub(r"/amp/?$", "", parsed.path)
    path = path.rstrip("/") or "/"
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in _TRACKING_PARAMS
    ]
    query = urlencode(sorted(query_pairs))
    return urlunparse((scheme, host, path, "", query, ""))


# A Factiva drn pseudo-href masquerading as a URL: "https:archive.
# newsarticle.<ACCESSION>" (no host, no slashes). These are document ids,
# not links — the markdown-link regex (https?://) cannot see them, so they
# bypassed citation validation in every brief that carried them, and the
# per-source citation gate counts their publication as uncited (run 17:
# the Washington Post's only citations were pseudo-hrefs, blocking an
# otherwise publishable brief).
_PSEUDO_ARCHIVE_URL = re.compile(
    r"^(?:https?:/{0,2})?(?:drn:)?archive\.newsarticle\.([A-Za-z0-9]+)$", re.IGNORECASE
)
# The Factiva article viewer, reachable through the user's own authorized
# EZproxy session — the same host every properly-captured citation uses.
_FACTIVA_VIEWER = (
    "https://global-factiva-com.ezproxy.lib.utexas.edu/du/article.aspx"
    "?accessionno={accession}&cat=a&drn=drn%3Aarchive.newsarticle.{accession}"
)


def repair_citation_url(url: str) -> str:
    """Rebuild a citable viewer URL from a drn pseudo-href; anything else
    passes through unchanged."""
    match = _PSEUDO_ARCHIVE_URL.match(url.strip())
    if match is None:
        return url
    accession = match.group(1)
    return _FACTIVA_VIEWER.format(accession=accession)


def normalize_headline(headline: str) -> str:
    """Lowercased, punctuation-free, stopword-free token string for comparison."""
    text = unicodedata.normalize("NFKD", headline)
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.lower()
    text = re.sub(r"[’'\"]", "", text)  # noqa: RUF001 — curly apostrophe is intentional
    text = re.sub(r"[^a-z0-9\s]", " ", text)
    tokens = [t for t in text.split() if t and t not in _STOPWORDS]
    return " ".join(tokens)


def _normalize_body_for_hash(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.lower()
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def content_hash(text: str) -> str:
    """Deterministic SHA-256 hash of normalized article text."""
    return hashlib.sha256(_normalize_body_for_hash(text).encode("utf-8")).hexdigest()


def word_count(text: str) -> int:
    return len(text.split())


def estimate_read_minutes(words: int, words_per_minute: int = 220) -> int:
    """Reading time in whole minutes, minimum 1 for non-empty content."""
    if words <= 0:
        return 0
    if words_per_minute <= 0:
        raise ValueError("words_per_minute must be positive")
    return max(1, round(words / words_per_minute))
