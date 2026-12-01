"""Sanitized DOM structure probe for adapting Factiva selectors.

The modern Factiva UI renders client-side, so the classic Newsstand selectors
may not match. This produces a **structure-only** outline of a live page —
tags, ids, roles, accessible labels, control labels, link shapes, frames — so
selectors can be adapted from real evidence.

Deliberately excludes article prose: paragraph text is never captured, every
captured string is truncated, and the output is written to the git-ignored
temp area. The goal is to describe the page's *shape*, not its content.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from urllib.parse import urlparse

from app.collectors.factiva_parser import parse_html

MAX_LABEL_CHARS = 80
MAX_ITEMS = 40


def _clip(text: str, limit: int = MAX_LABEL_CHARS) -> str:
    text = " ".join((text or "").split())
    return text[:limit] + ("…" if len(text) > limit else "")


def _attr_summary(node) -> str:
    """Identity-bearing attributes only (never text content)."""
    parts = []
    for name in ("id", "role", "aria-label", "name", "data-testid", "data-qa", "type"):
        value = node.get(name)
        if value:
            parts.append(f"{name}={_clip(value, 40)}")
    classes = node.get("class")
    if classes:
        # Class names help identify components even when generated.
        parts.append(f"class={_clip(classes, 60)}")
    return " ".join(parts)


@dataclass
class DomOutline:
    url: str = ""
    title: str = ""
    frame_count: int = 1
    frame_locations: list[str] = field(default_factory=list)
    element_counts: dict[str, int] = field(default_factory=dict)
    headings: list[str] = field(default_factory=list)
    selects: list[str] = field(default_factory=list)
    buttons: list[str] = field(default_factory=list)
    landmarks: list[str] = field(default_factory=list)
    link_samples: list[str] = field(default_factory=list)
    link_host_counts: dict[str, int] = field(default_factory=dict)
    publication_mentions: list[str] = field(default_factory=list)
    # How each Newsstand column identifies its publication (logo alt text,
    # link titles, header attributes) — the piece needed to map a column to
    # WSJ / NYT / WaPo / FT.
    newsstand_columns: list[str] = field(default_factory=list)
    image_alts: list[str] = field(default_factory=list)
    title_attributes: list[str] = field(default_factory=list)
    # Form controls — needed to drive the Search Builder (FT by search).
    form_inputs: list[str] = field(default_factory=list)
    forms: list[str] = field(default_factory=list)
    # For search results: where a row names its publication, relative to the
    # headline link. Reported as structure plus the matched publication key —
    # never the row's text.
    listing_rows: list[str] = field(default_factory=list)
    # How headlines are being found on this page, and how many each rule sees.
    headline_detection: str = ""
    # Where an article's body sits: container shape and size only, so
    # extraction can be aimed without capturing a word of the prose.
    body_candidates: list[str] = field(default_factory=list)


_PUBLICATION_PROBES = (
    "wall street journal",
    "new york times",
    "washington post",
    "financial times",
    "newsstand",
    "front page",
    "business",
    "markets",
)


def summarize_dom(html: str, url: str = "") -> DomOutline:
    """Structure-only outline of a page. Never captures paragraph prose."""
    from app.collectors.factiva_session import sanitize_url

    doc = parse_html(html)
    outline = DomOutline(url=sanitize_url(url))
    outline.title = _clip(doc.findtext(".//title") or "")

    for tag in (
        "div",
        "span",
        "a",
        "select",
        "option",
        "button",
        "table",
        "li",
        "iframe",
        "p",
        "img",  # publication logos may identify Newsstand columns
        "h3",
        "h4",
        "input",
        "form",
    ):
        count = len(doc.xpath(f".//{tag}"))
        if count:
            outline.element_counts[tag] = count

    for node in doc.xpath(".//h1|.//h2|.//h3|.//h4")[:MAX_ITEMS]:
        text = _clip(node.text_content())
        if text:
            outline.headings.append(f"<{node.tag}> {text}")

    for node in doc.xpath(".//select")[:MAX_ITEMS]:
        options = [_clip(o.text_content(), 40) for o in node.xpath(".//option")][:12]
        outline.selects.append(f"[{_attr_summary(node)}] options: {', '.join(options) or '(none)'}")

    for node in doc.xpath(".//button|.//*[@role='button']|.//*[@role='tab']")[:MAX_ITEMS]:
        label = _clip(node.text_content(), 40) or _clip(node.get("aria-label") or "", 40)
        if label or node.get("aria-label"):
            outline.buttons.append(f"{label} [{_attr_summary(node)}]")

    for node in doc.xpath(
        ".//*[@role='navigation' or @role='main' or @role='region' or @role='list'"
        " or @role='listbox' or @role='combobox' or @role='grid' or @aria-label]"
    )[:MAX_ITEMS]:
        summary = _attr_summary(node)
        if summary:
            outline.landmarks.append(f"<{node.tag}> {summary}")

    hosts: dict[str, int] = {}
    for node in doc.xpath(".//a[@href]"):
        href = node.get("href", "")
        host = urlparse(href).netloc or "(relative)"
        hosts[host] = hosts.get(host, 0) + 1
        if len(outline.link_samples) < MAX_ITEMS:
            label = _clip(node.text_content(), 60)
            path = urlparse(href).path or href
            outline.link_samples.append(f"{label or '(no text)'} -> {_clip(path, 70)}")
    outline.link_host_counts = dict(sorted(hosts.items(), key=lambda kv: -kv[1])[:12])

    outline.newsstand_columns = _describe_newsstand_columns(doc)
    outline.listing_rows = _describe_listing_rows(doc)
    outline.body_candidates = _describe_body_candidates(doc)
    from app.collectors.factiva_parser import headline_link_counts

    marked, heuristic = headline_link_counts(html)
    outline.headline_detection = (
        f"marked by Factiva (class *headline*): {marked}; "
        f"accepted by the length rule: {heuristic}; "
        f"in use: {'marked' if marked else 'length rule'}"
    )

    for node in doc.xpath(".//form")[:MAX_ITEMS]:
        outline.forms.append(
            f"[{_attr_summary(node)}] action={_clip(node.get('action') or '(none)', 60)} "
            f"method={node.get('method') or 'get'}"
        )
    # Text/search boxes and submit controls, with their labels where present.
    # Scanned by *kept* controls, not raw nodes: a page whose first hundred
    # inputs are hidden state would otherwise hide its Search button.
    for node in doc.xpath(".//input|.//textarea|.//button"):
        if len(outline.form_inputs) >= 60:
            break
        input_type = (node.get("type") or "text").lower()
        if input_type == "hidden":
            continue
        label = ""
        node_id = node.get("id")
        if node_id:
            for candidate in doc.xpath(f".//label[@for='{node_id}']"):
                label = _clip(candidate.text_content(), 40)
                break
        if not label and node.tag == "button":
            label = _clip(node.text_content(), 40)  # a control's own caption
        if not label and input_type in ("submit", "button", "reset"):
            # Submit captions live in @value; text-field values never appear.
            label = _clip(node.get("value") or "", 40)
        outline.form_inputs.append(
            f"<{node.tag} type={input_type}> [{_attr_summary(node)}]"
            + (
                f" placeholder='{_clip(node.get('placeholder') or '', 40)}'"
                if node.get("placeholder")
                else ""
            )
            + (f" label='{label}'" if label else "")
        )

    # Include images with no alt: the filename often names the publication.
    for node in doc.xpath(".//img")[:MAX_ITEMS]:
        alt = _clip(node.get("alt") or "", 60)
        src = _clip((node.get("src") or "").rsplit("/", 1)[-1], 40)
        if alt or src:
            outline.image_alts.append(f"alt='{alt or '(none)'}' src=…/{src or '(none)'}")

    for node in doc.xpath(".//*[@title]")[:MAX_ITEMS]:
        title = _clip(node.get("title") or "", 60)
        if title:
            outline.title_attributes.append(f"<{node.tag}> title='{title}'")

    # Where do publication names actually appear? Report the element shape
    # holding them, not the surrounding prose.
    body = doc.find("body")
    haystack = (body if body is not None else doc).text_content().lower()
    for probe in _PUBLICATION_PROBES:
        if probe not in haystack:
            continue
        # Report the *most specific* element holding the name: a wrapper
        # containing every publication also matches, but the tight element is
        # the one a selector should target.
        candidates = []
        for node in doc.xpath(".//*[not(self::script) and not(self::style)]"):
            text = " ".join((node.text_content() or "").split()).lower()
            if probe in text and len(text) <= 120:
                candidates.append((len(text), node))
        if candidates:
            _, node = min(candidates, key=lambda item: item[0])
            outline.publication_mentions.append(
                f"'{probe}' in <{node.tag}> [{_attr_summary(node) or 'no attrs'}]"
            )
    return outline


def _describe_body_candidates(doc) -> list[str]:
    """Containers that could hold an article body, by shape and size.

    Reports the element's identity, how many paragraphs it holds and how many
    characters of text — never the text itself. Enough to aim extraction,
    nothing that reproduces the article.
    """
    scored: list[tuple[int, str]] = []
    for node in doc.xpath(".//div|.//article|.//section|.//td"):
        paragraphs = len(node.xpath(".//p"))
        length = len(" ".join((node.text_content() or "").split()))
        if length < 200:
            continue
        # Prefer the tightest container: a wrapper holding the whole page
        # scores the same text as the body itself.
        children = len(node.xpath("./div|./article|./section"))
        scored.append(
            (
                length,
                f"<{node.tag}> {_attr_summary(node) or '(no attrs)'} | "
                f"paragraphs: {paragraphs} | characters: {length} | "
                f"block children: {children}",
            )
        )
    scored.sort(key=lambda item: -item[0])
    return [description for _, description in scored[:8]]


def _describe_listing_rows(doc) -> list[str]:
    """Where a results row names its publication, relative to the headline.

    Attribution reads the smallest block holding one headline; if the source
    name lives further out, every row comes back unattributed. This reports
    the ancestor chain with, for each level, how many other headline links it
    contains and which publication (if any) its text names — the matched
    key only, never the row's words.
    """
    from urllib.parse import parse_qs

    from app.collectors.factiva_config import attribution_sources
    from app.collectors.factiva_parser import (
        MIN_HEADLINE_CHARS,
        _article_links,
        match_source_label,
    )

    sources = attribution_sources()
    described: list[str] = []
    for index, link in enumerate(_article_links(doc)[:6]):
        # The href's *shape* decides how a row can be opened (click trigger vs
        # navigable URL), so report path and query keys — never query values.
        href = link.get("href", "")
        parsed_href = urlparse(href)
        href_shape = (
            f"href path='{_clip(parsed_href.path or href, 60)}'"
            f" query keys={sorted(parse_qs(parsed_href.query).keys())}"
        )
        if link.get("onclick"):
            href_shape += " | onclick=yes"
        if link.get("target"):
            href_shape += f" | target={_clip(link.get('target') or '', 20)}"
        lines = [f"row #{index}: a[{_attr_summary(link) or 'no attrs'}] | {href_shape}"]
        node = link
        for depth in range(1, 6):
            parent = node.getparent()
            if parent is None:
                break
            node = parent
            siblings = sum(
                1
                for a in parent.xpath(".//a[@href]")
                if a is not link
                and len(" ".join((a.text_content() or "").split())) >= MIN_HEADLINE_CHARS
            )
            matched = match_source_label(node.text_content(), sources)
            lines.append(
                f"    ancestor[{depth}] <{node.tag}> {_attr_summary(node) or '(no attrs)'}"
                f" | other headline links: {siblings}"
                f" | text length: {len(' '.join((node.text_content() or '').split()))}"
                f" | names publication: {matched or 'none'}"
            )
            if matched:
                break
        described.append("\n".join(lines))
    return described


def _describe_newsstand_columns(doc) -> list[str]:
    """Describe each Newsstand column around its section dropdown.

    The publication name is often a logo image or link title rather than
    text, so this reports the ancestor chain plus every identity-bearing
    attribute inside the column — enough to map a column to a publication.
    """
    described: list[str] = []
    selects = doc.xpath(
        ".//select[contains(translate(@class,'ABCDEFGHIJKLMNOPQRSTUVWXYZ',"
        "'abcdefghijklmnopqrstuvwxyz'),'newsstand')]"
    )
    for index, select in enumerate(selects):
        options = [_clip(o.text_content(), 30) for o in select.xpath(".//option")][:4]
        lines = [
            f"column #{index}: select[{_attr_summary(select)}] first options: "
            f"{', '.join(options) or '(none)'}"
        ]
        # Walk up to the column container and describe what identifies it.
        node = select
        for depth in range(1, 5):
            parent = node.getparent()
            if parent is None:
                break
            node = parent
            lines.append(
                f"    ancestor[{depth}] <{node.tag}> {_attr_summary(node) or '(no attrs)'}"
            )
            identity: list[str] = []
            for img in node.xpath(".//img[@alt]")[:3]:
                identity.append(f"img alt='{_clip(img.get('alt') or '', 50)}'")
            for titled in node.xpath(".//*[@title]")[:3]:
                identity.append(f"<{titled.tag}> title='{_clip(titled.get('title') or '', 50)}'")
            for head in node.xpath(".//h1|.//h2|.//h3")[:3]:
                text = _clip(head.text_content(), 50)
                if text:
                    identity.append(f"<{head.tag}> '{text}'")
            for anchor in node.xpath(".//a[@href]")[:2]:
                text = _clip(anchor.text_content(), 40)
                if text:
                    identity.append(f"a '{text}'")
            if identity:
                lines.append("      identity candidates: " + " | ".join(identity[:6]))
                break  # this ancestor names the column; no need to go wider
        described.append("\n".join(lines))
    return described


def format_outline(outline: DomOutline) -> str:
    lines = [
        f"URL (sanitized): {outline.url}",
        f"Title: {outline.title}",
        f"Frames: {outline.frame_count}",
    ]
    for location in outline.frame_locations:
        lines.append(f"  frame: {location}")
    lines.append(
        "Element counts: "
        + ", ".join(f"{tag}={count}" for tag, count in outline.element_counts.items())
    )

    def block(title: str, items: list[str]) -> None:
        lines.append(f"\n{title} ({len(items)}):")
        lines.extend(f"  - {item}" for item in items[:MAX_ITEMS])
        if not items:
            lines.append("  (none)")

    block("Headings", outline.headings)
    block("Select controls", outline.selects)
    lines.append(f"\nNewsstand columns ({len(outline.newsstand_columns)}):")
    if outline.newsstand_columns:
        lines.extend(outline.newsstand_columns)
    else:
        lines.append("  (none)")
    if outline.headline_detection:
        lines.append(f"\nHeadline detection: {outline.headline_detection}")
    block("Body candidates (shape and size only)", outline.body_candidates)
    lines.append(f"\nListing rows ({len(outline.listing_rows)}):")
    if outline.listing_rows:
        lines.extend(outline.listing_rows)
    else:
        lines.append("  (none)")
    block("Forms", outline.forms)
    block("Form inputs (name/id/type)", outline.form_inputs)
    block("Image alt text", outline.image_alts)
    block("Title attributes", outline.title_attributes)
    block("Buttons / tabs", outline.buttons)
    block("Landmarks & aria-labels", outline.landmarks)
    block("Publication-name mentions", outline.publication_mentions)
    lines.append(
        "\nLink hosts: " + ", ".join(f"{h}={c}" for h, c in outline.link_host_counts.items())
    )
    block("Link samples (text -> path)", outline.link_samples)
    return "\n".join(lines)
