"""Factiva session verification across every open browser page.

Factiva may open in a second tab or replace the original page via a popup, and
UT's EZproxy rewrites hostnames, so "the page we navigated" is not reliably
"the page showing Factiva". This module inspects *all* pages, picks the one
actually displaying Factiva, and decides the session status from evidence
rather than from a single hostname comparison.

Everything here is pure (URL + HTML in, verdict out) so the whole decision is
testable without a browser. Only sanitized ``host/path`` strings are exposed
for logging — never query parameters, cookies, or tokens.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlparse

from app.collectors.factiva_parser import (
    EZPROXY_HOST_SUFFIX,
    PageKind,
    classify_page,
    has_factiva_markers,
    is_factiva_host,
)

# The canonical UT EZproxy host for Factiva; other UT EZproxy hosts whose name
# contains "factiva" are equally valid.
CANONICAL_FACTIVA_HOST = "snapshot-factiva-com.ezproxy.lib.utexas.edu"

# Page kinds that prove we are inside an authenticated Factiva session.
_USABLE_KINDS = frozenset(
    {PageKind.NEWSSTAND, PageKind.ARTICLE, PageKind.VIEW_ALL, PageKind.EMPTY_EDITION}
)
# Page kinds that are genuine authentication walls.
_AUTH_KINDS = frozenset({PageKind.SSO_REDIRECT, PageKind.LOGIN, PageKind.UT_DATABASE_PAGE})


class SessionStatus(StrEnum):
    AUTHENTICATED = "AUTHENTICATED"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    # Factiva is loaded, but its DOM is not one we recognize.
    LAYOUT_CHANGED = "LAYOUT_CHANGED"
    # No page resembled Factiva or an auth wall at all.
    UNREACHABLE = "UNREACHABLE"


def sanitize_url(url: str) -> str:
    """``host/path`` only — query strings and fragments may carry session
    tokens, so they are never logged or displayed."""
    if not url:
        return "(blank)"
    parsed = urlparse(url)
    if not parsed.netloc:
        return parsed.path or "(blank)"
    path = parsed.path or "/"
    return f"{parsed.netloc}{path}"


def is_ezproxy_host(url: str) -> bool:
    return EZPROXY_HOST_SUFFIX in urlparse(url or "").netloc.lower()


def is_valid_factiva_host(url: str) -> bool:
    """Accept the canonical host, any UT EZproxy host naming Factiva, and
    Factiva's own hostnames. Hostname *differences* alone never mean the
    session failed — they are common with EZproxy rewrites."""
    host = urlparse(url or "").netloc.lower()
    if not host:
        return False
    if host == CANONICAL_FACTIVA_HOST:
        return True
    if EZPROXY_HOST_SUFFIX in host and "factiva" in host:
        return True
    return is_factiva_host(url)


@dataclass
class PageObservation:
    """One open browser page, reduced to what the decision needs."""

    url: str
    html: str
    index: int = 0

    @property
    def safe_location(self) -> str:
        return sanitize_url(self.url)

    @property
    def factiva_host(self) -> bool:
        return is_valid_factiva_host(self.url)

    @property
    def factiva_dom(self) -> bool:
        return has_factiva_markers(self.html)

    @property
    def kind(self) -> PageKind:
        return classify_page(self.html, url=self.url)

    def score(self) -> int:
        """How strongly this page looks like live Factiva (higher = better)."""
        kind = self.kind
        score = 0
        if self.factiva_host:
            score += 4
        if self.factiva_dom:
            score += 3
        if kind in _USABLE_KINDS:
            score += 3
        if kind in _AUTH_KINDS:
            score -= 5
        return score


@dataclass
class SessionVerdict:
    status: SessionStatus
    selected_index: int | None = None
    selected_location: str = ""
    selected_kind: PageKind | None = None
    reason: str = ""
    page_locations: list[str] = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        if self.page_locations is None:
            self.page_locations = []

    @property
    def ok(self) -> bool:
        return self.status == SessionStatus.AUTHENTICATED


def select_factiva_page(pages: list[PageObservation]) -> PageObservation | None:
    """Pick the page actually showing Factiva across all tabs/popups."""
    candidates = [p for p in pages if p.factiva_host or p.factiva_dom]
    if not candidates:
        return None
    # Highest evidence first; ties break toward the later page, which is the
    # popup/new tab EZproxy just opened.
    return max(candidates, key=lambda p: (p.score(), p.index))


def classify_session(pages: list[PageObservation]) -> SessionVerdict:
    """Decide the session status from every open page.

    AUTH_REQUIRED is returned only for a real authentication wall — never
    merely because a hostname differed from the configured one.
    """
    locations = [p.safe_location for p in pages]
    selected = select_factiva_page(pages)

    if selected is not None:
        kind = selected.kind
        if kind in _AUTH_KINDS:
            return SessionVerdict(
                status=SessionStatus.AUTH_REQUIRED,
                selected_index=selected.index,
                selected_location=selected.safe_location,
                selected_kind=kind,
                reason="Factiva returned an explicit sign-in page",
                page_locations=locations,
            )
        if kind in _USABLE_KINDS:
            return SessionVerdict(
                status=SessionStatus.AUTHENTICATED,
                selected_index=selected.index,
                selected_location=selected.safe_location,
                selected_kind=kind,
                reason="Factiva is loaded and its layout is recognized",
                page_locations=locations,
            )
        # Factiva is loaded (host and/or branding) but the DOM is unfamiliar:
        # that is a layout problem, not an authentication problem.
        return SessionVerdict(
            status=SessionStatus.LAYOUT_CHANGED,
            selected_index=selected.index,
            selected_location=selected.safe_location,
            selected_kind=kind,
            reason="Factiva is loaded but its page layout was not recognized",
            page_locations=locations,
        )

    for page in pages:
        if page.kind in _AUTH_KINDS:
            return SessionVerdict(
                status=SessionStatus.AUTH_REQUIRED,
                selected_index=page.index,
                selected_location=page.safe_location,
                selected_kind=page.kind,
                reason="redirected to an authentication page",
                page_locations=locations,
            )
    return SessionVerdict(
        status=SessionStatus.UNREACHABLE,
        reason="no open page resembled Factiva or a sign-in page",
        page_locations=locations,
    )


def format_diagnostics(verdict: SessionVerdict) -> list[str]:
    """Human-readable, sanitized session diagnostics."""
    lines = [f"Open pages: {len(verdict.page_locations)}"]
    selected_is_factiva = verdict.status in (
        SessionStatus.AUTHENTICATED,
        SessionStatus.LAYOUT_CHANGED,
    )
    for index, location in enumerate(verdict.page_locations):
        marker = ""
        if index == verdict.selected_index:
            # Be precise: on an auth wall the selected page is the redirect
            # target, not Factiva itself.
            marker = " <-- selected as Factiva" if selected_is_factiva else " <-- selected"
        lines.append(f"  [{index}] {location}{marker}")
    if verdict.selected_index is None:
        lines.append("  (no page selected as Factiva)")
    kind = verdict.selected_kind.value if verdict.selected_kind else "n/a"
    lines.append(f"Classification: {verdict.status.value} (page kind: {kind})")
    if verdict.reason:
        lines.append(f"Reason: {verdict.reason}")
    return lines
