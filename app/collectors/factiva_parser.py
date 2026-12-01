"""Pure HTML parsing for Factiva pages — no browser, no network.

Every function here takes an HTML string and returns data, which makes the
whole Factiva surface testable against synthetic fixtures.

Selector strategy (deliberately tolerant, since Factiva's markup varies by
tenant and release): prefer semantic signals — visible publication names,
`<select>` option text, accessible labels, link targets carrying Factiva
document identifiers — over generated CSS classes. When the structure cannot
be recognized at all we report SOURCE_LAYOUT_CHANGED rather than guessing.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date as date_type
from datetime import datetime
from enum import StrEnum
from typing import Any
from urllib.parse import parse_qs, urlparse

from lxml import html as lxml_html

from app.collectors.factiva_config import FactivaPublicationConfig

# --- Page classification ---------------------------------------------------


class PageKind(StrEnum):
    NEWSSTAND = "newsstand"
    VIEW_ALL = "view_all"
    ARTICLE = "article"
    LOGIN = "login"
    SSO_REDIRECT = "sso_redirect"
    CHALLENGE = "challenge"
    ACCESS_DENIED = "access_denied"
    EMPTY_EDITION = "empty_edition"
    SEARCH_RESULTS = "search_results"
    # The UT Libraries database page that links into Factiva. Seeing this when
    # we expected Factiva means the EZproxy session is not established.
    UT_DATABASE_PAGE = "ut_database_page"
    # Factiva is loaded (host and/or branding) but the DOM is unfamiliar —
    # a layout problem, never an authentication problem.
    FACTIVA_UNRECOGNIZED = "factiva_unrecognized"
    UNKNOWN = "unknown"


_LOGIN_MARKERS = (
    "sign in to factiva",
    "factiva login",
    "please log in",
    "log in to continue",
    "session has expired",
    "your session has timed out",
    "enter your username and password",
)
_SSO_MARKERS = (
    "utexas",
    "ut eid",
    "uteid",
    "duo security",
    "two-factor authentication",
    "single sign-on",
    "shibboleth",
    "idp.",
)
# Duo prompt wording, not the bare word: "duo" alone matched story text
# ("dynamic duo") on EZproxy pages, whose injected utexas host is an SSO
# marker. Duo's own hosts are detected by URL (is_ut_login_url), unchanged.
# No leading \b: page text is joined without separators ("loginverify").
_TWO_FACTOR_WORD_RE = re.compile(
    r"duo (?:security|push|mobile|prompt|passcode)\b"
    r"|(?:verify|approve|authenticate|confirm)(?:\s+\w+){0,4}?\s+(?:with|in|using|via)\s+duo\b"
)
_CHALLENGE_MARKERS = (
    "verify you are human",
    "are you a robot",
    "captcha",
    "unusual traffic",
    "automated access",
    "suspected automation",
    "unusual activity from your",
)
_DENIED_MARKERS = (
    "access denied",
    "not entitled",
    "no entitlement",
    "you do not have permission",
    "subscription does not include",
    "your account is not authorized",
)
_EMPTY_MARKERS = (
    "no articles",
    "no documents",
    "no results",
    "0 results",
    "no publications available",
    "nothing to display",
)

# UT Austin routes licensed databases through EZproxy; the authenticated
# Factiva host looks like snapshot-factiva-com.ezproxy.lib.utexas.edu.
EZPROXY_HOST_SUFFIX = "ezproxy.lib.utexas.edu"
_FACTIVA_HOST_TOKENS = ("factiva", "snapshot-factiva")
# Paths that are a valid Factiva landing page (home / Newsstand).
_FACTIVA_HOME_PATHS = (
    "/pages/index",
    "/np/default.aspx",
    "/pages/home",
    "/pages/newsstand",
    "/sb/simplesearch.aspx",
)
_FACTIVA_CONTENT_MARKERS = (
    "factiva",
    "newsstand",
    "dow jones",
)
# Reliable in-page evidence that we are looking at the Factiva application:
# branding, the Newsstand, or its source/publication controls.
_FACTIVA_UI_MARKERS = (
    "factiva",
    "dow jones",
    "newsstand",
    "source list",
    "publications list",
    "my publications",
)
# Visible text / accessible labels UT Libraries uses for a database link.
_DB_ACCESS_LINK_TEXTS = (
    "factiva",
    "access factiva",
    "connect to factiva",
    "go to factiva",
    "access now",
    "access this database",
    "connect to database",
    "view now",
    "launch",
)

# Factiva accession numbers: a short source prefix, an 8-digit date, then a
# lowercase/digit suffix — e.g. WSJO000020260727ek7r0001s and the single-letter
# form seen in Newsstand links, J000000020260727em7r0001j.
_DOC_ID_RE = re.compile(r"\b([A-Z][A-Z0-9]{1,9}\d{8}[a-z0-9]{6,12})\b")
# Newsstand headline links look like: archive.newsarticle.<accession number>
_DOC_ID_HREF_RE = re.compile(r"(?:archive\.newsarticle\.|article\.)([A-Za-z0-9]{16,40})")
_DOC_ID_PARAM_KEYS = (
    "an",
    "accessionnumber",
    "accession_number",
    "articleid",
    "article_id",
    "docid",
    "document_id",
)

_DATE_FORMATS = (
    "%d %B %Y",
    "%d %b %Y",
    # Factiva's Newsstand date dropdowns use this form: 27-Jul-2026.
    "%d-%b-%Y",
    "%d-%B-%Y",
    "%B %d, %Y",
    "%b %d, %Y",
    "%Y-%m-%d",
    "%m/%d/%Y",
    "%d/%m/%Y",
    "%d %B %Y %H:%M",
)

_NAV_LINK_TEXTS = frozenset(
    t.lower()
    for t in (
        "view all",
        "view all articles",
        "more",
        "next",
        "previous",
        "back",
        "home",
        "help",
        "sign out",
        "log out",
        "print",
        "save",
        "email",
        "download",
        "search",
        "alerts",
        "newsletters",
        "my account",
        "settings",
        "newsstand",
        "skip to content",
    )
)

_BOILERPLATE_LINE_RE = re.compile(
    r"(?i)^\s*("
    r"copyright\b|\(c\)\s*\d{4}|©|all rights reserved|"
    r"document\s+[A-Z0-9]{10,}|"
    r"\d[\d,]*\s+words\s*$|"
    # The popup viewer's metadata line: "27 July 2026, 582 words, English, A1".
    r"\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}\s*,\s*\d[\d,]*\s+words\b|"
    r"reproduced with permission|redistribution\b|"
    r"search summary|related (articles|results)|back to (top|results)|"
    r"print\s*\|\s*|download\s+(pdf|article)|save to list|"
    r"factiva\b.*(dow jones|licens)|"
    r"english\s*$|page \d+\s*$"
    r")"
)


_BLOCK_TAGS = frozenset(
    [
        "p",
        "div",
        "br",
        "li",
        "tr",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "section",
        "article",
        "header",
        "footer",
        "td",
        "th",
        "ul",
        "ol",
        "table",
    ]
)


def _text(node) -> str:
    return " ".join((node.text_content() or "").split())


def _lined_text(node) -> str:
    """Text content with block-level boundaries preserved as newlines.

    Factiva article metadata ("By ...", "Section: ...") sits on separate lines
    separated by <br>/<div>; flattening everything to one line makes labelled
    fields run into each other.
    """
    parts: list[str] = []

    def walk(element) -> None:
        if element.tag in _BLOCK_TAGS:
            parts.append("\n")
        if element.text:
            parts.append(element.text)
        for child in element:
            walk(child)
            if child.tail:
                parts.append(child.tail)
        if element.tag in _BLOCK_TAGS:
            parts.append("\n")

    walk(node)
    lines = [" ".join(line.split()) for line in "".join(parts).splitlines()]
    return "\n".join(line for line in lines if line)


def _lower_page_text(doc) -> str:
    body = doc.find("body")
    return _text(body if body is not None else doc).lower()


def parse_html(html: str):
    return lxml_html.fromstring(html or "<html></html>")


# --- EZproxy / Factiva URL helpers ----------------------------------------


def is_factiva_host(url: str) -> bool:
    """True for Factiva itself or Factiva behind UT's EZproxy."""
    host = urlparse(url or "").netloc.lower()
    return bool(host) and any(token in host for token in _FACTIVA_HOST_TOKENS)


def is_ezproxy_factiva_url(url: str) -> bool:
    """The authenticated state we wait for: Factiva *through UT's EZproxy*."""
    host = urlparse(url or "").netloc.lower()
    return EZPROXY_HOST_SUFFIX in host and any(t in host for t in _FACTIVA_HOST_TOKENS)


def is_factiva_home_url(url: str) -> bool:
    """A Factiva landing page (``/Pages/Index`` on the snapshot UI, or the
    classic Newsstand path)."""
    if not is_factiva_host(url):
        return False
    path = (urlparse(url).path or "/").lower().rstrip("/") or "/"
    return path == "/" or any(path.startswith(p) for p in _FACTIVA_HOME_PATHS)


def is_ut_login_url(url: str) -> bool:
    """UT SSO / EZproxy login, i.e. the session is not established."""
    parsed = urlparse(url or "")
    host = parsed.netloc.lower()
    path = (parsed.path or "").lower()
    if not host:
        return False
    if "login.utexas.edu" in host or "idp" in host or "duosecurity" in host:
        return True
    if EZPROXY_HOST_SUFFIX not in host:
        return False
    # EZproxy's own login endpoint sits on the proxy host, in two shapes:
    # a /login (or /menu) path, and — the one that took Factiva out on
    # 2026-08-04 — the dedicated `login.` host, which PRESERVES the
    # requested path (login.ezproxy…/Pages/Index) so no path marker exists.
    # Proxied publisher hosts rewrite dots to dashes, so a bare "login"
    # label can only be EZproxy's own.
    if host.split(":")[0].split(".")[0] == "login":
        return True
    return "/login" in path or "/menu" in path


def is_duosecurity_url(url: str) -> bool:
    """Duo's own verification page.

    Distinguished from the broad login test so the wait can SIT on Duo rather
    than treat it as a dead sign-in wall: a trusted device completes it with
    no interaction. Duo is never automated or clicked — only waited for.
    """
    return "duosecurity" in urlparse(url or "").netloc.lower()


def is_ut_sso_form_url(url: str) -> bool:
    """The ONLY kind of page where stored UT credentials may be typed.

    Deliberately much narrower than :func:`is_ut_login_url`: UT's own
    identity provider, never EZproxy's login and never a publisher's sign-in
    form. Dow Jones serves one at
    ``sso-accounts-dowjones-com.ezproxy.lib.utexas.edu/login-page`` — that
    matches the broad "are we signed in?" test, and typing UT credentials
    into it would hand a university password to a third party (live,
    2026-08-05). Its recovery is the library entry link, not a form fill.
    """
    host = urlparse(url or "").netloc.lower().split(":")[0]
    if not host or EZPROXY_HOST_SUFFIX in host:
        return False
    if host != "utexas.edu" and not host.endswith(".utexas.edu"):
        return False
    return any(marker in host for marker in ("login", "idp", "shib"))


def is_ut_library_url(url: str) -> bool:
    """The UT Libraries guide/database page (the authentication entry point)."""
    host = urlparse(url or "").netloc.lower()
    return "lib.utexas.edu" in host and EZPROXY_HOST_SUFFIX not in host


def find_database_access_links(html: str, base_url: str = "") -> list[tuple[str, str]]:
    """Find the Factiva access link on a UT Libraries database page.

    Matches on visible link text and accessible labels (aria-label, title)
    rather than generated classes, and prefers links that already point at
    EZproxy or Factiva. Returns (label, href) pairs, best first.
    """
    doc = parse_html(html)
    scored: list[tuple[int, str, str]] = []
    for anchor in doc.xpath(".//a[@href]"):
        href = _absolute(anchor.get("href", ""), base_url)
        if not href or href.startswith("#"):
            continue
        label = _text(anchor) or (anchor.get("aria-label") or anchor.get("title") or "").strip()
        probe = " ".join(
            filter(
                None,
                [
                    label.lower(),
                    (anchor.get("aria-label") or "").lower(),
                    (anchor.get("title") or "").lower(),
                ],
            )
        )
        href_lower = href.lower()
        score = 0
        if "factiva" in href_lower:
            score += 4
        if EZPROXY_HOST_SUFFIX in href_lower:
            score += 3
        if "factiva" in probe:
            score += 2
        elif any(text in probe for text in _DB_ACCESS_LINK_TEXTS):
            score += 1
        if score:
            scored.append((score, label or href, href))
    scored.sort(key=lambda item: -item[0])
    return [(label, href) for _, label, href in scored]


_CAPTCHA_FRAME_TOKENS = ("recaptcha", "hcaptcha", "turnstile", "captcha")


def captcha_frames(frame_urls: Sequence[str]) -> list[str]:
    """Frame URLs belonging to a bot-detection widget.

    Factiva runs one on its search results. Detecting it is not a step
    toward solving it: nothing here ever touches the widget. Its presence
    alongside real results means we are being scored, which is fine; its
    presence *instead of* results means we are being challenged, and the run
    must stop rather than retry.
    """
    found: list[str] = []
    for url in frame_urls:
        lowered = (url or "").lower()
        if any(token in lowered for token in _CAPTCHA_FRAME_TOKENS):
            found.append(url)
    return found


def is_saml_in_flight(html: str) -> bool:
    """True for an auto-submitting SAML form (SSO handshake still in progress).

    Shibboleth bounces through pages that POST a SAMLResponse back to the
    service provider via JavaScript. Sampling one of those mid-flight must not
    be mistaken for "sign-in required" — the session may be perfectly valid.
    """
    if not html:
        return False
    doc = parse_html(html)
    has_saml_field = bool(
        doc.xpath(".//input[@name='SAMLResponse' or @name='SAMLRequest' or @name='RelayState']")
    )
    if not has_saml_field:
        return False
    # A form the user is expected to submit themselves is not "in flight";
    # an auto-submitted one (script, or no visible submit control) is.
    text = _lower_page_text(doc)
    if _has_login_form(doc):
        return False
    auto_submit = bool(doc.xpath(".//script")) or "javascript is disabled" in text
    return auto_submit or "continue" in text


def has_factiva_markers(html: str) -> bool:
    """Reliable in-page evidence of the Factiva application.

    Looks for branding, Newsstand/source controls, or the ``/Pages/…`` shell
    the snapshot UI links to — enough to tell "Factiva is loaded" apart from
    "we are on some other site", independent of hostname.
    """
    if not html:
        return False
    doc = parse_html(html)
    title = " ".join((doc.findtext(".//title") or "").lower().split())
    text = _lower_page_text(doc)
    probe = f"{title} {text[:8000]}"
    if any(marker in probe for marker in _FACTIVA_UI_MARKERS):
        return True
    # The snapshot UI links internally to /Pages/... routes.
    for anchor in doc.xpath(".//a[@href]")[:80]:
        href = (anchor.get("href") or "").lower()
        if "/pages/" in href or "factiva" in href:
            return True
    return False


def _has_login_form(doc) -> bool:
    """An explicit sign-in form (password field) — the only content signal
    strong enough to call a Factiva-hosted page an authentication wall."""
    return bool(doc.xpath(".//input[translate(@type,'PASSWORD','password')='password']"))


def classify_page(html: str, url: str = "") -> PageKind:
    """Identify the kind of page we landed on (never bypass, only report).

    ``url`` is the page's final URL after redirects; it disambiguates cases
    the markup alone cannot — notably the EZproxy/UT login bounce and the
    Factiva home page (``/Pages/Index``), whose SPA shell carries little
    recognizable structure on first paint.
    """
    doc = parse_html(html)
    text = _lower_page_text(doc)
    title = " ".join((doc.findtext(".//title") or "").lower().split())
    probe = f"{title} {text[:6000]}"

    if any(m in probe for m in _CHALLENGE_MARKERS):
        return PageKind.CHALLENGE
    if any(m in probe for m in _DENIED_MARKERS):
        return PageKind.ACCESS_DENIED
    # A bounce back to UT SSO / EZproxy login means the session expired.
    if url and is_ut_login_url(url):
        return PageKind.SSO_REDIRECT

    has_login_form = _has_login_form(doc)
    # UT SSO requires a real sign-in form (or Duo) — not merely the word
    # "utexas", which EZproxy injects into every proxied Factiva page.
    # "Duo" as a word: a substring test read article text mentioning a
    # "duopoly" (with EZproxy's injected "utexas") as a sign-in page.
    if any(m in probe for m in _SSO_MARKERS) and (
        has_login_form or _TWO_FACTOR_WORD_RE.search(probe)
    ):
        return PageKind.SSO_REDIRECT
    if any(m in probe for m in _LOGIN_MARKERS):
        return PageKind.LOGIN
    # Landing on the UT Libraries database page means EZproxy never handed us
    # a Factiva session.
    if url and is_ut_library_url(url) and find_database_access_links(html):
        return PageKind.UT_DATABASE_PAGE

    # From here on, hostname/branding evidence says Factiva itself is loaded.
    factiva_evidence = (bool(url) and is_factiva_host(url)) or has_factiva_markers(html)
    if factiva_evidence and has_login_form:
        return PageKind.LOGIN  # explicit sign-in page served by Factiva

    # The Newsstand opens articles in a popup on the same page, so the modal
    # must be recognized before the Newsstand structure behind it is.
    if article_modal_node(doc) is not None:
        return PageKind.ARTICLE
    if doc.xpath("//*[@data-factiva-article or @id='articleContent' or @id='article']"):
        return PageKind.ARTICLE
    if _has_newsstand_structure(doc):
        if any(m in probe for m in _EMPTY_MARKERS) and not _article_links(doc):
            return PageKind.EMPTY_EDITION
        return PageKind.NEWSSTAND
    # A list of headlines Factiva itself marks as such IS a results page.
    # Requiring the word "results" made the live View All read as
    # unrecognized, and the WSJ silently lost most of its listings.
    if _marked_headline_links(doc):
        return PageKind.VIEW_ALL
    if _article_links(doc) and ("results" in probe or "view all" in probe):
        return PageKind.VIEW_ALL
    if any(m in probe for m in _EMPTY_MARKERS):
        return PageKind.EMPTY_EDITION
    # Factiva's home/Newsstand (e.g. /Pages/Index) is a valid landing page even
    # when its publication columns have not rendered into the markup yet.
    if (url and is_factiva_home_url(url)) and any(m in probe for m in _FACTIVA_CONTENT_MARKERS):
        return PageKind.NEWSSTAND
    if _looks_like_article(doc):
        return PageKind.ARTICLE
    # Factiva is loaded but we do not recognize this view: a layout problem,
    # never an authentication problem.
    if factiva_evidence:
        return PageKind.FACTIVA_UNRECOGNIZED
    return PageKind.UNKNOWN


def auth_signal(html: str, url: str = "") -> str:
    """Why a page looked like an authentication wall.

    Returns one of *our own* literal markers (or a fixed token), never text
    taken from the page — so it is always safe to log. Declaring
    AUTH_REQUIRED sends the user through UT sign-in and Duo, so when that
    happens the run should say exactly what triggered it.
    """
    if url and is_ut_login_url(url):
        return "url:ut-login"
    doc = parse_html(html)
    probe = f"{' '.join((doc.findtext('.//title') or '').lower().split())} {_lower_page_text(doc)[:6000]}"
    if _has_login_form(doc):
        return "form:password-field"
    for marker in _LOGIN_MARKERS:
        if marker in probe:
            return f"marker:{marker}"
    for marker in _SSO_MARKERS:
        if marker in probe:
            return f"sso-marker:{marker}"
    if url and is_ut_library_url(url):
        return "url:ut-library"
    return "unknown"


def _has_newsstand_structure(doc) -> bool:
    """Newsstand = several publication blocks, each with a section select."""
    selects = doc.xpath("//select")
    if not selects:
        return False
    return bool(_section_select_nodes(doc)) and bool(_article_links(doc))


def _looks_like_article(doc) -> bool:
    paragraphs = [p for p in doc.xpath("//p") if len(_text(p).split()) >= 15]
    return len(paragraphs) >= 3


# --- Small helpers ---------------------------------------------------------


def parse_date_text(text: str) -> date_type | None:
    cleaned = " ".join((text or "").replace(",", ", ").split())
    cleaned = re.sub(r"^(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+", "", cleaned, flags=re.I)
    cleaned = re.sub(r"\s+\(.*\)$", "", cleaned)
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    match = re.search(r"(\d{4})-(\d{2})-(\d{2})", cleaned)
    if match:
        try:
            return date_type(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            return None
    return None


def extract_document_id(href: str, *extra_text: str) -> str:
    """Pull a Factiva accession/document id from a link or nearby attributes."""
    if href:
        query = parse_qs(urlparse(href).query)
        for key, values in query.items():
            if key.lower() in _DOC_ID_PARAM_KEYS and values:
                candidate = values[0].strip()
                if candidate:
                    return candidate
        # Newsstand form: archive.newsarticle.<accession number>
        href_match = _DOC_ID_HREF_RE.search(href)
        if href_match:
            return href_match.group(1)
        match = _DOC_ID_RE.search(href)
        if match:
            return match.group(1)
    for text in extra_text:
        if not text:
            continue
        match = _DOC_ID_RE.search(text)
        if match:
            return match.group(1)
    return ""


def strip_session_params(url: str) -> str:
    """Remove Factiva session/tracking parameters so URLs dedupe cleanly."""
    if not url:
        return ""
    parsed = urlparse(url)
    keep: list[str] = []
    for key, values in parse_qs(parsed.query).items():
        if key.lower() in {
            "sessionid",
            "session_id",
            "sid",
            "jsessionid",
            "token",
            "cookie",
            "_sessionid",
            "napc",
            "cache",
            "ts",
            "timestamp",
            "rand",
        }:
            continue
        for value in values:
            keep.append(f"{key}={value}")
    query = "&".join(sorted(keep))
    # Relative links (Factiva's own hrefs) must stay relative — prefixing a
    # bare "://" would corrupt them.
    if parsed.scheme and parsed.netloc:
        rebuilt = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    else:
        rebuilt = parsed.path
    return f"{rebuilt}?{query}" if query else rebuilt


def is_navigable_href(href: str) -> bool:
    """A URL a browser can actually be sent to.

    The live Newsstand's "View All" control is ``href="javascript:void(0);"``
    — a script handler, not a destination. Navigating to those aborts.
    """
    cleaned = (href or "").strip().lower()
    return bool(cleaned) and not cleaned.startswith(("#", "javascript:", "mailto:", "about:"))


def is_article_trigger_href(href: str) -> bool:
    """A headline link that only a click can open.

    Live Newsstand headlines are ``<a class="article-view-trigger">`` whose
    href is either ``#`` or the pseudo-target
    ``archive.newsarticle.<accession>``. Neither is a destination: navigating
    to them loads nothing (the verified cause of the 0-word extractions), so
    the row must be clicked and the article read from the popup it opens.
    """
    cleaned = (href or "").strip()
    if not cleaned:
        return False
    if not is_navigable_href(cleaned):
        return True
    return bool(_DOC_ID_HREF_RE.search(cleaned))


def _absolute(url: str, base_url: str) -> str:
    if not url:
        return ""
    if url.startswith(("http://", "https://")):
        return url
    if not base_url:
        return url
    from urllib.parse import urljoin

    return urljoin(base_url, url)


def _view_all_href(container, base_url: str) -> str:
    """The container's View All link, only when it is a real destination."""
    for anchor in container.xpath(".//a[@href]"):
        if "view all" in _text(anchor).lower():
            href = anchor.get("href", "")
            if is_navigable_href(href):
                return _absolute(href, base_url)
            return ""  # JS-driven control: pagination unavailable via URL
    return ""


# --- Newsstand structure ---------------------------------------------------


def _select_nodes(doc) -> list:
    # Relative XPath: "//select" from an element still searches the entire
    # document, which would count every column's controls, not this one's.
    return doc.xpath(".//select")


def _option_texts(select) -> list[str]:
    return [_text(o) for o in select.xpath(".//option") if _text(o)]


def _is_date_select(select) -> bool:
    options = _option_texts(select)
    if not options:
        return False
    parsed = [parse_date_text(o) for o in options]
    return sum(1 for p in parsed if p is not None) >= max(1, len(options) // 2)


def _is_section_select(select) -> bool:
    if _is_date_select(select):
        return False
    options = _option_texts(select)
    if not options:
        return False
    label = " ".join(
        [
            select.get("name", ""),
            select.get("id", ""),
            select.get("aria-label", ""),
            select.get("title", ""),
        ]
    ).lower()
    if "date" in label or "edition" in label:
        return False
    if "section" in label:
        return True
    joined = " ".join(options).lower()
    return any(
        hint in joined
        for hint in ("front page", "business", "market", "world", "section", "news", "companies")
    )


def _section_select_nodes(doc) -> list:
    return [s for s in _select_nodes(doc) if _is_section_select(s)]


# Shorter anchors are navigation ("Next", "original"), not headlines.
MIN_HEADLINE_CHARS = 12

# Factiva marks headline anchors with a language-prefixed class (enHeadline,
# frHeadline...). When present it is far more reliable than any text
# heuristic — the live results page's menu items are long enough to pass one.
_HEADLINE_CLASS_RE = re.compile(r"(?i)headline")
# The Newsstand's article links: <h4 class="article-headline">
#   <a class="article-view-trigger">
_ARTICLE_TRIGGER_RE = re.compile(r"(?i)article-view-trigger")
_HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4", "h5", "h6"})
# Page furniture whose links are never article headlines.
_CHROME_CLASS_RE = re.compile(
    r"(?i)\b(dj_header|user-nav|dropdown-menu|site-nav|footer|breadcrumb|toolbar)"
)


def _in_page_chrome(node) -> bool:
    """True when this link lives in navigation rather than in content."""
    current = node
    for _ in range(8):
        current = current.getparent()
        if current is None:
            return False
        classes = current.get("class") or ""
        if classes and _CHROME_CLASS_RE.search(classes):
            return True
        identifier = current.get("id") or ""
        if identifier and _CHROME_CLASS_RE.search(identifier):
            return True
    return False


def _marked_headline_links(doc) -> list:
    """Anchors Factiva itself labels as headlines.

    Two markings seen live: the anchor carries a headline class
    (``enHeadline`` on results pages), or the anchor opens an article from
    inside a headline element (``<h4 class="article-headline"><a
    class="article-view-trigger">`` on the Newsstand).
    """
    found: list = []
    seen: set[int] = set()
    for anchor in doc.xpath(".//a"):
        if not _text(anchor):
            continue
        classes = anchor.get("class") or ""
        marked = bool(_HEADLINE_CLASS_RE.search(classes) or _ARTICLE_TRIGGER_RE.search(classes))
        if not marked:
            # A *heading* marked as a headline wraps its link — but only a
            # heading. A container class ("headline-row", "headlineList")
            # would also sweep in the row's source-name link, which is
            # exactly the link attribution needs to read separately.
            node = anchor
            for _ in range(3):
                node = node.getparent()
                if node is None:
                    break
                if node.tag in _HEADING_TAGS and _HEADLINE_CLASS_RE.search(node.get("class") or ""):
                    marked = True
                    break
        if marked and id(anchor) not in seen:
            seen.add(id(anchor))
            found.append(anchor)
    return found


def headline_link_counts(html: str) -> tuple[int, int]:
    """(anchors Factiva marks as headlines, anchors the length rule accepts).

    Diagnostic only. When the marked count is far below the heuristic count,
    the marking is being read too narrowly and listings are being lost.
    """
    doc = parse_html(html)
    return len(_marked_headline_links(doc)), len(_heuristic_article_links(doc))


def _article_links(doc) -> list:
    # Prefer Factiva's own headline marking when the page provides it.
    marked = _marked_headline_links(doc)
    if marked:
        return marked
    return _heuristic_article_links(doc)


def _heuristic_article_links(doc) -> list:
    links = []
    # Relative XPath: in lxml, "//a" from an element still searches the whole
    # document, which would leak other publications' links into a column.
    for a in doc.xpath(".//a[@href]"):
        text = _text(a)
        if not text or len(text) < MIN_HEADLINE_CHARS:
            continue
        if text.lower() in _NAV_LINK_TEXTS:
            continue
        if _in_page_chrome(a):
            # Menu entries ("Market Data Charts", "Suggested Reading") are
            # long enough to pass the length test but are not headlines.
            continue
        href = a.get("href", "")
        # Factiva often opens articles via JS; keep those that carry an id.
        if (
            href.startswith("#") or href.lower().startswith("javascript:")
        ) and not extract_document_id("", a.get("id", ""), a.get("data-an", ""), href):
            continue
        links.append(a)
    return links


@dataclass
class PublicationBlock:
    """One publication column on the Newsstand."""

    display_name: str
    node: object = None
    sections: list[str] = field(default_factory=list)
    dates: list[date_type] = field(default_factory=list)
    date_texts: list[str] = field(default_factory=list)
    view_all_url: str = ""


def _publication_label_candidates(doc) -> list[tuple[str, object]]:
    """(label, node) pairs that might name a publication.

    On the live Newsstand the publication is a **logo image**, so its name is
    in `alt` rather than in text; titles and aria-labels are also used. Text
    content alone misses every column.
    """
    candidates: list[tuple[str, object]] = []
    for node in doc.xpath(".//img[@alt]|.//*[@title]|.//*[@aria-label]|.//*[@data-publication]"):
        for attribute in ("alt", "title", "aria-label", "data-publication"):
            value = node.get(attribute)
            if value and len(value) <= 120:
                candidates.append((" ".join(value.split()), node))
    for node in doc.xpath(
        ".//h1|.//h2|.//h3|.//h4|.//caption|.//legend|.//a|.//span|.//div|.//td|.//th"
    ):
        text = _text(node)
        if text and len(text) <= 120:
            candidates.append((text, node))
    return candidates


def _ancestor_block(node, doc):
    """Walk up to the container that holds this publication's controls."""
    current = node
    for _ in range(6):
        parent = current.getparent()
        if parent is None:
            break
        current = parent
        if current.xpath(".//select") and current.xpath(".//a[@href]"):
            return current
    return current if current is not None else doc


def find_publication_blocks(
    html: str, configs: list[FactivaPublicationConfig], base_url: str = ""
) -> dict[str, PublicationBlock]:
    """Locate each configured publication's column by its visible name."""
    doc = parse_html(html)
    blocks: dict[str, PublicationBlock] = {}

    candidates = _publication_label_candidates(doc)
    for config in configs:
        if config.key in blocks:
            continue
        # Pick the most specific node naming this publication: a wrapper div
        # containing every column also "matches", so prefer the shortest label.
        matches = [
            (label, node) for label, node in candidates if config.matches_display_name(label)
        ]
        for text, node in sorted(matches, key=lambda item: len(item[0])):
            container = _ancestor_block(node, doc)
            # The container must be ONE Newsstand column. Publication names
            # also appear as article-source labels in other page areas; those
            # walk up to a wrapper holding every column, which would mix all
            # publications' sections and dates together.
            if len(_section_select_nodes(container)) != 1:
                continue
            sections: list[str] = []
            dates: list[date_type] = []
            date_texts: list[str] = []
            for select in container.xpath(".//select"):
                if _is_date_select(select):
                    for option in _option_texts(select):
                        parsed = parse_date_text(option)
                        if parsed is not None:
                            dates.append(parsed)
                            date_texts.append(option)
                elif _is_section_select(select):
                    sections.extend(_option_texts(select))
            view_all = _view_all_href(container, base_url)
            blocks[config.key] = PublicationBlock(
                display_name=text,
                node=container,
                sections=[s for s in dict.fromkeys(sections) if s],
                dates=dates,
                date_texts=date_texts,
                view_all_url=view_all,
            )
            break

    # Fallback: the live Newsstand carries no readable publication label on
    # its columns, but each paper's section vocabulary identifies it.
    missing = [c for c in configs if c.key not in blocks]
    if missing:
        blocks.update(_identify_columns_by_sections(doc, missing, blocks, base_url))
    return blocks


def _newsstand_column_containers(doc) -> list:
    """Every element that looks like one Newsstand column (exactly one
    section select, plus headline links)."""
    containers: list = []
    seen: set[int] = set()
    for select in doc.xpath(".//select"):
        if not _is_section_select(select):
            continue
        node = select
        for _ in range(6):
            parent = node.getparent()
            if parent is None:
                break
            node = parent
            if len(_section_select_nodes(node)) == 1 and node.xpath(".//a[@href]"):
                if id(node) not in seen:
                    seen.add(id(node))
                    containers.append(node)
                break
    return containers


def has_newsstand_columns(html: str) -> bool:
    """True when the page shows at least one Newsstand publication column.

    Used to confirm the browser is back on the Newsstand before operating a
    column's controls.
    """
    if not html:
        return False
    return bool(_newsstand_column_containers(parse_html(html)))


def _identify_columns_by_sections(
    doc,
    configs: list[FactivaPublicationConfig],
    already: dict[str, PublicationBlock],
    base_url: str,
) -> dict[str, PublicationBlock]:
    """Match unlabeled columns to publications by their section vocabulary.

    Factiva's section names differ per paper (WSJ "Heard On The Street", NYT
    "Business/Financial Desk", WaPo "A Section"), which identifies a column
    even when the markup names no publication.
    """
    claimed = {id(block.node) for block in already.values()}
    found: dict[str, PublicationBlock] = {}

    scored: list[tuple[int, str, Any, list[str]]] = []
    for container in _newsstand_column_containers(doc):
        if id(container) in claimed:
            continue
        sections: list[str] = []
        for select in container.xpath(".//select"):
            if _is_section_select(select):
                sections.extend(_option_texts(select))
        for config in configs:
            score = config.signature_score(sections)
            if score >= 2:  # two distinctive sections is a confident match
                scored.append((score, config.key, container, sections))

    # Highest-confidence pairings first; each column and paper used once.
    used_columns: set[int] = set()
    for _score, key, container, sections in sorted(scored, key=lambda item: -item[0]):
        if key in found or id(container) in used_columns:
            continue
        used_columns.add(id(container))
        dates: list[date_type] = []
        date_texts: list[str] = []
        for select in container.xpath(".//select"):
            if _is_date_select(select):
                for option in _option_texts(select):
                    parsed = parse_date_text(option)
                    if parsed is not None:
                        dates.append(parsed)
                        date_texts.append(option)
        view_all = _view_all_href(container, base_url)
        config = next(c for c in configs if c.key == key)
        found[key] = PublicationBlock(
            display_name=f"{config.display_name} (identified by sections)",
            node=container,
            sections=[s for s in dict.fromkeys(sections) if s],
            dates=dates,
            date_texts=date_texts,
            view_all_url=view_all,
        )
    return found


def latest_edition_date(dates: list[date_type], today: date_type) -> date_type | None:
    """Newest edition on or before today (Factiva lists recent editions)."""
    eligible = [d for d in dates if d <= today]
    if eligible:
        return max(eligible)
    return max(dates) if dates else None


# --- Listing extraction ----------------------------------------------------


@dataclass
class ParsedListing:
    headline: str
    factiva_url: str = ""
    # The row's href exactly as the page carries it (absolutized, but with
    # every query parameter intact). ``factiva_url`` is session-stripped for
    # dedupe and storage; the live article viewer, however, may need those
    # very parameters — navigating the stripped URL returned an empty page
    # (live run 20:12). Used for opening only, never stored or logged whole.
    raw_href: str = ""
    publisher_url: str = ""
    document_id: str = ""
    byline: str = ""
    deck: str = ""
    published_date: date_type | None = None
    position: int = 0
    # Which publication the row itself names, when it names one. Search
    # results mix publications, so this is what proves a row's attribution.
    source_label: str = ""
    # The length the row itself announces ("812 words"); 0 when it shows none.
    word_count: int = 0


# (publication key, names that publication may be printed under)
SourceNames = Sequence[tuple[str, Sequence[str]]]


def match_source_label(text: str, sources: SourceNames) -> str:
    """Which known publication a results row names, or "".

    Longest name wins, so "The Wall Street Journal" is not shadowed by a
    shorter alias. Word-boundary matching only — a title must never be
    detected inside another word.
    """
    probe = " ".join((text or "").split()).lower()
    if not probe:
        return ""
    best_key, best_length = "", 0
    for key, names in sources:
        for name in names:
            cleaned = " ".join((name or "").lower().split())
            if len(cleaned) < 3 or len(cleaned) <= best_length:
                continue
            pattern = r"\b" + re.escape(cleaned).replace(r"\ ", r"\s+") + r"\b"
            if re.search(pattern, probe):
                best_key, best_length = key, len(cleaned)
    return best_key


def _nearby_text(link, limit: int = 400) -> str:
    """Text of the listing row around a headline link (deck/byline/date)."""
    parent = link.getparent()
    if parent is None:
        return ""
    row = parent
    for _ in range(2):
        candidate = row.getparent()
        if candidate is None:
            break
        if len(_text(candidate)) > limit * 2:
            break
        row = candidate
    full = _text(row)
    headline = _text(link)
    return full.replace(headline, " ", 1).strip()[:limit]


def _own_row_text(link, headline: str, headline_ids: set[int] | None = None) -> str:
    """Text of the smallest block holding this headline *and no other*.

    ``_nearby_text`` deliberately widens to pick up decks, and on a results
    page it can widen across the whole list — which would let one row's
    source name label every row. Attribution must never be that loose.

    "Another headline" means another *headline* link, not any long anchor.
    A results row names its source in a link of its own ("Financial Times"),
    and treating that as a neighbouring headline stopped the walk one level
    short of the very name it was looking for.
    """
    best = link
    node = link
    for _ in range(4):
        parent = node.getparent()
        if parent is None:
            break
        others = [
            a
            for a in parent.xpath(".//a[@href]")
            if a is not link
            and (
                id(a) in headline_ids
                if headline_ids is not None
                else len(_text(a)) >= MIN_HEADLINE_CHARS
            )
        ]
        if others:
            break
        best = parent
        node = parent
    return _text(best).replace(headline, " ", 1).strip()


_BYLINE_RE = re.compile(r"(?i)\bby\s+([A-Z][\w.'-]+(?:\s+[A-Z][\w.'-]+){0,3})")
_WORDS_RE = re.compile(r"(?i)\b(\d[\d,]*)\s+words\b")
# Separator characters Factiva puts around deck text: space, period, pipe,
# hyphen-minus, en dash (U+2013), em dash (U+2014).
_DECK_TRIM_CHARS = " .|-\u2013\u2014"


def extract_listings(
    html: str,
    base_url: str = "",
    container=None,
    sources: SourceNames = (),
) -> list[ParsedListing]:
    """Extract article listings from a Newsstand column, View-All, or search
    results page.

    ``sources`` enables per-row publication attribution: search results are
    not scoped to one title, so each row must say which paper it came from.
    """
    doc = container if container is not None else parse_html(html)
    listings: list[ParsedListing] = []
    seen_hrefs: set[str] = set()

    article_links = _article_links(doc)
    headline_ids = {id(link) for link in article_links}
    for index, link in enumerate(article_links):
        headline = _text(link)
        href = _absolute(link.get("href", ""), base_url)
        doc_id = extract_document_id(
            link.get("href", ""),
            link.get("id", "") or "",
            link.get("data-an", "") or "",
            link.get("data-document-id", "") or "",
        )
        dedupe_key = doc_id or strip_session_params(href) or headline.lower()
        if dedupe_key in seen_hrefs:
            continue
        seen_hrefs.add(dedupe_key)

        context = _nearby_text(link)
        byline_match = _BYLINE_RE.search(context)
        listing_date = parse_date_text(context[:80]) or _find_date_in_text(context)
        deck = context
        if byline_match:
            deck = deck.replace(byline_match.group(0), " ").strip()
        # The row's OWN text: the widened context can reach a neighbouring
        # row and read that article's length as this one's.
        words_match = _WORDS_RE.search(_own_row_text(link, headline, headline_ids))
        deck = _WORDS_RE.sub(" ", deck).strip(_DECK_TRIM_CHARS)

        publisher_url = ""
        for candidate in link.xpath("./ancestor::*[position()<=3]//a[@href]"):
            candidate_href = candidate.get("href", "")
            if candidate_href.startswith("http") and "factiva" not in candidate_href.lower():
                publisher_url = candidate_href
                break

        listings.append(
            ParsedListing(
                headline=headline,
                factiva_url=strip_session_params(href),
                raw_href=href,
                publisher_url=publisher_url,
                document_id=doc_id,
                byline=byline_match.group(1) if byline_match else "",
                deck=deck[:300],
                published_date=listing_date,
                position=index,
                word_count=int(words_match.group(1).replace(",", "")) if words_match else 0,
                source_label=(
                    match_source_label(_own_row_text(link, headline, headline_ids), sources)
                    if sources
                    else ""
                ),
            )
        )
    return listings


def _find_date_in_text(text: str) -> date_type | None:
    match = re.search(
        r"(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4}"
        r"|\d{1,2}-[A-Za-z]{3,9}-\d{4}"  # Factiva: 27-Jul-2026
        r"|[A-Za-z]{3,9}\s+\d{1,2},\s*\d{4}"
        r"|\d{4}-\d{2}-\d{2})",
        text or "",
    )
    return parse_date_text(match.group(1)) if match else None


def find_next_page_url(html: str, base_url: str = "") -> str:
    """Pagination link on a View-All/results page, if present.

    JS-driven pagination (javascript:/# hrefs) yields "" — clicking those is
    not URL navigation.
    """
    doc = parse_html(html)
    for a in doc.xpath("//a[@href]"):
        label = _text(a).lower()
        rel = (a.get("rel") or "").lower()
        if label in {"next", "next page", ">", "»"} or "next" in rel:
            href = a.get("href", "")
            if is_navigable_href(href):
                return _absolute(href, base_url)
    return ""


# --- Full-text article parsing --------------------------------------------


@dataclass
class ParsedArticle:
    ok: bool
    headline: str = ""
    body_text: str = ""
    byline: str = ""
    section: str = ""
    published_date: date_type | None = None
    document_id: str = ""
    publisher_url: str = ""
    word_count: int = 0
    reject_reason: str = ""
    # Which configured publication the article view itself names ("" when it
    # names none). Lets the collector verify attribution per article.
    source_key: str = ""


MIN_ARTICLE_WORDS = 120
# Site chrome that must never be mistaken for an article headline.
_CHROME_TITLES = frozenset(
    ["factiva", "dow jones", "dow jones factiva", "factiva - dow jones", "factiva.com"]
)


def _is_chrome_headline(text: str) -> bool:
    return " ".join((text or "").lower().split()) in _CHROME_TITLES


_TRUNCATION_MARKERS = (
    "to continue reading",
    "preview only",
    "first 100 words",
    "article preview",
    "subscribe to read",
)
# Applied line-by-line against _lined_text() so labels never bleed together.
_LABELLED_FIELD_RE = {
    "section": re.compile(r"(?i)^\s*section\s*[:\-]\s*(.+?)\s*$"),
    "byline": re.compile(r"(?i)^\s*(?:by|byline)\s*[:\-]?\s+(.+?)\s*$"),
    "date": re.compile(r"(?i)^\s*(?:published|date)\s*[:\-]\s*(.+?)\s*$"),
}
_LABEL_WORDS = re.compile(r"(?i)\b(section|published|date|words|document)\b\s*[:\-]?")


# The Newsstand's article viewer, read off the live DOM: clicking a headline
# trigger opens a SimpleModal popup holding the full text as <p> children
# (div#divArticlePopup > #dj_modal-article-wrap > #dj_modal-article).
_ARTICLE_MODAL_IDS = ("dj_modal-article", "divArticlePopup")
# The modal names the article's own publication in a dj_article_sn element.
# Listing rows use a different class (article-source), and those rows are
# still in the DOM behind the modal — matching them would read some other
# paper's row as this article's source.
_ARTICLE_SOURCE_CLASS_RE = re.compile(r"(?i)\bdj_article_sn\b")


def _substantial_blocks(node) -> list[str]:
    """Text blocks of ≥15 words, however the markup draws their boundaries.

    The WSJ's popup renders body paragraphs as <p>; another paper's popup
    filled with article text yet parsed as "not an article" because it holds
    almost none (live run 18:28) — so block boundaries, not tag names, decide.
    """
    return [line for line in _lined_text(node).splitlines() if len(line.split()) >= 15]


def article_modal_node(doc):
    """The article popup, when it is open and actually holds article text.

    The Newsstand is still in the DOM behind the modal, so callers must check
    this *before* treating the page as a Newsstand. An empty or still-loading
    modal (too little substantial text) is not an article view.
    """
    candidates = [
        node for modal_id in _ARTICLE_MODAL_IDS for node in doc.xpath(f".//*[@id='{modal_id}']")
    ]
    candidates.extend(doc.xpath(".//*[contains(@class,'simplemodal-data')]"))
    for node in candidates:
        if len(_substantial_blocks(node)) >= 3:
            return node
    return None


def article_source_key(scope, sources: SourceNames) -> str:
    """Which configured publication the article view itself names, or "".

    Read only from the modal's explicit source element — never from body
    text, where another paper's name may legitimately appear inside a story.
    Absence means "no claim", not "no match".
    """
    if sources is None or not len(sources):
        return ""
    for node in scope.xpath(".//*[@class]"):
        if not _ARTICLE_SOURCE_CLASS_RE.search(node.get("class") or ""):
            continue
        matched = match_source_label(_text(node), sources)
        if matched:
            return matched
    return ""


# Article body containers, semantic ids/roles before classes.
_BODY_CONTAINER_XPATHS = (
    "//*[@id='articleContent']",
    "//*[@id='article']",
    "//article",
    "//*[@data-factiva-article]",
    "//*[@role='main']",
    "//main",
    "//*[contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'articlebody')]",
    "//*[contains(translate(@id,'ABCDEFGHIJKLMNOPQRSTUVWXYZ','abcdefghijklmnopqrstuvwxyz'),'articlebody')]",
)
# The viewer's metadata announces the article's length ("842 words").
_ANNOUNCED_WORDS_RE = re.compile(r"(?i)\b(\d{1,3}(?:,\d{3})+|\d+)\s+words\b")


def _candidate_body_groups(doc) -> list[list]:
    """Every matching container group, in priority order.

    The first match used to win outright, so a container holding only the
    headline and lead (~40 words) hid a body in a later-matching container
    and the article was rejected as too_short (FT, live 2026-09-28).
    """
    groups = []
    for xpath in _BODY_CONTAINER_XPATHS:
        nodes = doc.xpath(xpath)
        if nodes:
            groups.append(nodes)
    return groups


def _word_total(paragraphs: list[str]) -> int:
    return len(" ".join(_clean_paragraphs(paragraphs)).split())


def _node_paragraphs(node, headline: str) -> list[str]:
    """A container's paragraphs: its <p> elements — unless those hold less
    than an article (a lead/standfirst <p> over a body drawn as other block
    elements), in which case its block lines, whichever carries more text."""
    p_nodes = node.xpath(".//p")
    if not p_nodes:
        return [line for line in (node.text_content() or "").splitlines() if line.strip()]
    p_texts = [_text(p) for p in p_nodes]
    if _word_total(p_texts) >= MIN_ARTICLE_WORDS:
        return p_texts
    lined = [line for line in _lined_text(node).splitlines() if line != headline]
    return lined if _word_total(lined) > _word_total(p_texts) else p_texts


# Page-flow fallback guards. Chrome containers — by tag, or by an id/class
# naming navigation, legal or related content — never feed the page flow.
_CHROME_TAGS = frozenset(["nav", "header", "footer", "aside"])
_CHROME_ATTR_RE = re.compile(
    r"(?i)related|recommend|footer|header|sidebar|breadcrumb|navigation|navbar|menu"
    r"|copyright|legal|disclaimer|cookie|promo|(?:^|[\s_-])(?:nav|aside|chrome)(?:$|[\s_-])"
)
_PAGE_FLOW_MIN_PARAGRAPH_WORDS = 15
# A page announcing its length must yield most of it from the page flow.
_PAGE_FLOW_MIN_ANNOUNCED_SHARE = 0.6


def _in_paragraph_chrome(node) -> bool:
    for ancestor in node.iterancestors():
        tag = ancestor.tag if isinstance(ancestor.tag, str) else ""
        if tag.lower() in _CHROME_TAGS:
            return True
        attrs = f"{ancestor.get('id') or ''} {ancestor.get('class') or ''}"
        if attrs.strip() and _CHROME_ATTR_RE.search(attrs):
            return True
    return False


def _page_flow_paragraphs(doc) -> list[str]:
    """The page's substantial <p> paragraphs outside site chrome."""
    flow = []
    for p in doc.xpath("//p"):
        text = _text(p)
        if len(text.split()) >= _PAGE_FLOW_MIN_PARAGRAPH_WORDS and not _in_paragraph_chrome(p):
            flow.append(text)
    return flow


def _page_flow_acceptable(doc, page_flow: list[str], containers_empty: bool) -> bool:
    if not (containers_empty or len(page_flow) >= 3):
        return False
    body = doc.find("body")
    announced = _announced_words(_text(body if body is not None else doc))
    if announced < MIN_ARTICLE_WORDS:
        return True
    return _word_total(page_flow) >= announced * _PAGE_FLOW_MIN_ANNOUNCED_SHARE


def _page_body_paragraphs(doc, headline: str) -> list[str]:
    """Body paragraphs of a standalone article page.

    Containers are tried in priority order and the first that holds an
    article wins. Failing that, the page's own <p> flow — only substantial
    paragraphs (>=15 words) outside nav/header/footer/aside/related-content
    containers, and, when the page announces its length ("842 words"), only
    if the flow holds at least 60% of it. Otherwise the fullest attempt, so
    a rejection reports the most text the page offered.
    """
    attempts: list[list[str]] = []
    for group in _candidate_body_groups(doc):
        paragraphs = [para for node in group for para in _node_paragraphs(node, headline)]
        if _word_total(paragraphs) >= MIN_ARTICLE_WORDS:
            return paragraphs
        attempts.append(paragraphs)
    page_flow = _page_flow_paragraphs(doc)
    containers_empty = all(_word_total(a) == 0 for a in attempts)
    if _page_flow_acceptable(doc, page_flow, containers_empty):
        attempts.append(page_flow)
    return max(attempts, key=_word_total) if attempts else []


def _announced_words(page_text: str) -> int:
    match = _ANNOUNCED_WORDS_RE.search(page_text[:3000])
    return int(match.group(1).replace(",", "")) if match else 0


def _clean_paragraphs(paragraphs: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in paragraphs:
        text = " ".join(raw.split())
        if not text:
            continue
        if _BOILERPLATE_LINE_RE.match(text):
            continue
        if len(text.split()) < 4 and not text.endswith((".", "?", "!", '"')):
            continue  # stray UI labels / metadata fragments
        if text in cleaned:
            continue  # repeated metadata blocks
        cleaned.append(text)
    return cleaned


def parse_article(html: str, page_url: str = "", sources: SourceNames = ()) -> ParsedArticle:
    """Extract one Factiva article, rejecting non-article pages safely.

    Works on both article shapes seen live: a standalone article page, and
    the Newsstand's popup viewer — where the article modal sits on top of the
    Newsstand, and everything (body, metadata, source) must be read from the
    modal alone or the page behind it bleeds in.
    """
    kind = classify_page(html)
    if kind in (
        PageKind.LOGIN,
        PageKind.SSO_REDIRECT,
        PageKind.CHALLENGE,
        PageKind.ACCESS_DENIED,
    ):
        return ParsedArticle(ok=False, reject_reason=kind.value)
    if kind in (PageKind.NEWSSTAND, PageKind.SEARCH_RESULTS, PageKind.VIEW_ALL):
        return ParsedArticle(ok=False, reject_reason="not_an_article_page")

    doc = parse_html(html)
    modal = article_modal_node(doc)
    scope = modal if modal is not None else doc
    if modal is not None:
        page_text = _text(modal)
    else:
        page_text = _text(doc.find("body") if doc.find("body") is not None else doc)

    headline = ""
    for xpath in (".//h1", ".//*[@id='headline']", ".//*[@data-headline]", ".//title"):
        try:
            nodes = scope.xpath(xpath)
        except Exception:
            continue
        if nodes:
            headline = _text(nodes[0])
            if _is_chrome_headline(headline):
                # The article viewer's <title> is literally "Factiva"; four
                # live articles shipped under that name and the site chrome
                # even leaked into clustering similarity. Site names are not
                # headlines — leave it empty so the listing's headline wins.
                headline = ""
                continue
            if headline:
                break

    paragraphs: list[str] = []
    if modal is not None:
        # Prefer real <p> paragraphs; when the popup draws its body with
        # other block elements, fall back to line boundaries.
        p_texts = [_text(p) for p in modal.xpath(".//p")]
        if sum(1 for text in p_texts if len(text.split()) >= 15) >= 3:
            paragraphs = p_texts
        else:
            paragraphs = _lined_text(modal).splitlines()
    else:
        paragraphs = _page_body_paragraphs(doc, headline)

    cleaned = _clean_paragraphs(paragraphs)
    body = "\n\n".join(cleaned)
    words = len(body.split())

    lowered = page_text.lower()
    if any(marker in lowered for marker in _TRUNCATION_MARKERS) and words < MIN_ARTICLE_WORDS * 2:
        return ParsedArticle(ok=False, reject_reason="truncated_preview")
    if words < MIN_ARTICLE_WORDS:
        # Say when the page itself announces a full-length article: that
        # separates "the view held only the lead" from "the row was a brief".
        announced = _announced_words(page_text)
        detail = f"; page announces {announced}" if announced >= MIN_ARTICLE_WORDS else ""
        return ParsedArticle(
            ok=False, reject_reason=f"too_short ({words} words{detail})", headline=headline
        )

    section = ""
    byline = ""
    published = None
    if modal is not None:
        lined = _lined_text(modal)
    else:
        lined = _lined_text(doc.find("body") if doc.find("body") is not None else doc)
    for line in lined.splitlines()[:60]:
        for field_name, pattern in _LABELLED_FIELD_RE.items():
            match = pattern.match(line)
            if not match:
                continue
            # A metadata line may still carry a trailing label on the same row.
            value = " ".join(_LABEL_WORDS.split(match.group(1))[0].split())[:200]
            if not value:
                continue
            if field_name == "section" and not section:
                section = value
            elif field_name == "byline" and not byline:
                byline = value
            elif field_name == "date" and published is None:
                published = parse_date_text(value)
    if not byline:
        match = _BYLINE_RE.search(page_text[:1500])
        byline = match.group(1) if match else ""
    if published is None:
        published = _find_date_in_text(page_text[:2000])

    publisher_url = ""
    for a in scope.xpath(".//a[@href]"):
        href = a.get("href", "")
        if (
            href.startswith("http")
            and "factiva" not in href.lower()
            and "dowjones" not in href.lower()
        ):
            publisher_url = href
            break

    return ParsedArticle(
        ok=True,
        headline=headline,
        body_text=body,
        byline=byline,
        section=section,
        published_date=published,
        document_id=extract_document_id(page_url, page_text[-4000:]),
        publisher_url=publisher_url,
        word_count=words,
        source_key=article_source_key(scope, sources),
    )
