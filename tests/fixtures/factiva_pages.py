"""Synthetic Factiva page fixtures.

Every byte here is invented for testing: the markup is a plausible-shaped
Newsstand/article layout written from scratch, and all headlines and body
text are fabricated. No real Factiva HTML and no publisher article text is
stored in this repository.
"""

from __future__ import annotations

TODAY = "27 July 2026"
YESTERDAY = "26 July 2026"

_SENTENCE = (
    "Officials said the decision followed several weeks of internal review, and "
    "analysts described the outcome as consistent with recent guidance. "
)


def _body(paragraphs: int = 6) -> str:
    return "\n".join(
        f"<p>{_SENTENCE * 3} Paragraph {i + 1} adds further detail for testing.</p>"
        for i in range(paragraphs)
    )


def _listing(
    headline: str,
    doc_id: str,
    byline: str = "Jane Reporter",
    date: str = TODAY,
    words: int = 842,
    publisher_url: str = "",
) -> str:
    extra = f'<a href="{publisher_url}">original</a>' if publisher_url else ""
    return f"""
      <li class="hdl">
        <a href="/ha/default.aspx?an={doc_id}&amp;sessionId=ABC123">{headline}</a>
        <div class="meta">By {byline} | {date} | {words} words</div>
        {extra}
      </li>"""


def _column(
    title: str,
    sections: list[str],
    dates: list[str],
    listings: str,
    view_all_href: str = "",
    slug: str = "pub",
) -> str:
    section_options = "\n".join(f"<option>{s}</option>" for s in sections)
    date_options = "\n".join(f"<option>{d}</option>" for d in dates)
    view_all = f'<a class="viewall" href="{view_all_href}">View All</a>' if view_all_href else ""
    return f"""
    <div class="np-col">
      <h3 class="np-title">{title}</h3>
      <label for="{slug}-section">Section</label>
      <select id="{slug}-section" name="{slug}SectionSelect">
        {section_options}
      </select>
      <label for="{slug}-date">Date</label>
      <select id="{slug}-date" name="{slug}DateSelect">
        {date_options}
      </select>
      <ul class="hdl-list">{listings}</ul>
      {view_all}
    </div>"""


def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>{title}</title></head>
<body>
  <div id="chrome">
    <a href="/np/default.aspx">Newsstand</a>
    <a href="/ha/search.aspx">Search</a>
    <a href="/logout">Sign Out</a>
  </div>
  {body}
</body></html>"""


WSJ_FRONT_LISTINGS = (
    _listing(
        "Federal Reserve Holds Benchmark Rate Steady for Fifth Meeting",
        "WSJO000020260727ek7r0001s",
        publisher_url="https://www.wsj.com/economy/central-banking/fed-holds-rate-steady-abc123",
    )
    + _listing(
        "Regional Lender Agrees to Sixteen Billion Dollar Merger", "WSJO000020260727ek7r0002t"
    )
    + _listing(
        "Chip Suppliers Warn of Grid Constraints on Data Centers", "WSJO000020260727ek7r0003u"
    )
    + _listing("Local High School Wins State Swimming Championship", "WSJO000020260727ek7r0004v")
)

WSJ_BUSINESS_LISTINGS = (
    # Deliberate cross-section duplicate of the merger story (same doc id).
    _listing("Regional Lender Agrees to Sixteen Billion Dollar Merger", "WSJO000020260727ek7r0002t")
    + _listing("Industrial Group Reports Weaker Quarterly Orders", "WSJO000020260727ek7r0005w")
    + _listing("Opinion: The Case for Patience on Rate Cuts", "WSJO000020260727ek7r0006x")
)

NYT_FRONT_LISTINGS = (
    _listing("Central Bank Keeps Rates Unchanged Amid Mixed Signals", "NYTF000020260727ek7r0101a")
    + _listing("Senate Advances Long-Stalled Data Privacy Measure", "NYTF000020260727ek7r0102b")
    + _listing("Celebrity Wedding Draws Crowds Downtown", "NYTF000020260727ek7r0103c")
)

WAPO_FRONT_LISTINGS = _listing(
    "Rate Decision Prolongs Squeeze on Household Borrowers", "WAPO000020260727ek7r0201d"
) + _listing("Privacy Bill Clears Procedural Hurdle in Senate", "WAPO000020260727ek7r0202e")

FT_FRONT_LISTINGS = _listing(
    "Dollar Firms After US Rate Decision as Investors Reassess", "FTFT000020260727ek7r0301f"
) + _listing(
    "Eurozone Factory Output Contracts at Fastest Pace in a Year", "FTFT000020260727ek7r0302g"
)


def newsstand(include_ft: bool = True) -> str:
    """Newsstand: US with publication columns. FT optionally on this page."""
    columns = [
        _column(
            "The Wall Street Journal",
            ["Front Page", "Business & Finance", "Money & Investing", "World News"],
            [TODAY, YESTERDAY],
            WSJ_FRONT_LISTINGS,
            view_all_href="/np/viewall.aspx?pub=WSJ&section=front",
            slug="wsj",
        ),
        _column(
            "The New York Times",
            ["Front Page", "Business", "World News"],
            [TODAY, YESTERDAY],
            NYT_FRONT_LISTINGS,
            slug="nyt",
        ),
        _column(
            "The Washington Post",
            ["Front Page", "Business", "World News"],
            [TODAY, YESTERDAY],
            WAPO_FRONT_LISTINGS,
            slug="wapo",
        ),
    ]
    if include_ft:
        columns.append(
            _column(
                "Financial Times",
                ["Front Page", "Companies & Markets", "World News"],
                [TODAY, YESTERDAY],
                FT_FRONT_LISTINGS,
                slug="ft",
            )
        )
    nav = "" if include_ft else '<a class="carousel-next" href="/np/default.aspx?page=2">Next</a>'
    return _page(
        "Factiva Newsstand: US",
        f'<h1>Newsstand: US</h1><div id="np-grid">{"".join(columns)}</div>{nav}',
    )


def newsstand_page_two() -> str:
    """Second carousel page holding FT (publication not on page one)."""
    column = _column(
        "Financial Times",
        ["Front Page", "Companies & Markets", "World News"],
        [TODAY, YESTERDAY],
        FT_FRONT_LISTINGS,
        slug="ft",
    )
    return _page("Factiva Newsstand: US", f'<h1>Newsstand: US</h1><div id="np-grid">{column}</div>')


def newsstand_section_switched(
    publication: str, listings: str, sections: list[str], view_all_href: str = ""
) -> str:
    """Newsstand after a section dropdown change (single column response)."""
    column = _column(
        publication, sections, [TODAY, YESTERDAY], listings, view_all_href=view_all_href, slug="sel"
    )
    return _page("Factiva Newsstand: US", f'<div id="np-grid">{column}</div>')


def newsstand_missing_section() -> str:
    """WSJ column that does not offer Business & Finance at all."""
    column = _column(
        "The Wall Street Journal",
        ["Front Page", "Sports"],
        [TODAY],
        WSJ_FRONT_LISTINGS,
        slug="wsj",
    )
    return _page("Factiva Newsstand: US", f'<div id="np-grid">{column}</div>')


def newsstand_stale_dates() -> str:
    """Only older editions available (weekend/holiday)."""
    column = _column(
        "The Wall Street Journal",
        ["Front Page", "Business & Finance"],
        ["24 July 2026", "23 July 2026"],
        WSJ_FRONT_LISTINGS,
        slug="wsj",
    )
    return _page("Factiva Newsstand: US", f'<div id="np-grid">{column}</div>')


def view_all(page: int = 1) -> str:
    """View-All results page, with pagination on page one."""
    if page == 1:
        rows = WSJ_FRONT_LISTINGS + _listing(
            "Treasury Yields Edge Higher After Auction", "WSJO000020260727ek7r0007y"
        )
        pager = '<a href="/np/viewall.aspx?pub=WSJ&section=front&page=2">Next</a>'
    else:
        rows = _listing(
            "Manufacturing Survey Points to Softer New Orders", "WSJO000020260727ek7r0008z"
        )
        pager = ""
    return _page(
        "Factiva Search Results",
        f'<h1>View All Results</h1><ul class="hdl-list">{rows}</ul>{pager}',
    )


def _search_row(
    headline: str, doc_id: str, source: str, date: str = TODAY, words: int = 812
) -> str:
    """A Search Builder results row, which names its source publication."""
    return f"""
      <li class="hdl">
        <a href="/ha/default.aspx?an={doc_id}">{headline}</a>
        <div class="meta">{date} | {source} | {words} words | English</div>
      </li>"""


FT_SEARCH_ROWS = (
    _search_row(
        "Dollar Firms After US Rate Decision as Investors Reassess",
        "FTFT000020260727ek7r0301f",
        "Financial Times",
    )
    + _search_row(
        "Eurozone Factory Output Contracts at Fastest Pace in a Year",
        "FTFT000020260727ek7r0302g",
        "Financial Times",
    )
    + _search_row(
        "Lex: Utilities Face a Costly Decade of Grid Renewal",
        "FTFT000020260727ek7r0303h",
        "Financial Times (FT.Com)",
    )
)


def search_results(rows: str = FT_SEARCH_ROWS) -> str:
    """Search Builder results page (sources named per row)."""
    return _page(
        "Factiva Search Results",
        f'<h1>Search Results</h1><ul class="hdl-list">{rows}</ul>',
    )


def search_results_mixed() -> str:
    """Results where the source restriction did NOT hold — other papers
    appear alongside the FT and must never be credited to it."""
    return search_results(
        FT_SEARCH_ROWS
        + _search_row(
            "Regional Lender Agrees to Sixteen Billion Dollar Merger",
            "WSJO000020260727ek7r0002t",
            "The Wall Street Journal",
        )
        + _search_row(
            "Senate Advances Long-Stalled Data Privacy Measure",
            "NYTF000020260727ek7r0102b",
            "The New York Times",
        )
    )


# The live results page's chrome: menu entries long enough to pass a
# length-based headline test, which is exactly how they got collected.
_LIVE_SEARCH_CHROME = """
  <div id="dj_header-wrap" class="dj_header-wrap clearfix">
    <ul class="user-nav dj_header-nav">
      <li id="navmbm0"><ul class="dropdown-menu">
        <li><a href="/mss/default.aspx">Saved Searches</a></li>
        <li><a href="/chrt/default.aspx">Market Data Charts</a></li>
      </ul></li>
      <li id="navmbm1"><ul class="dropdown-menu">
        <li><a href="/rss/editorsChoice.aspx">Suggested Reading</a></li>
      </ul></li>
      <li id="navmbm13"><ul class="dropdown-menu">
        <li><a href="/en/Support/Supportmain.asp">Customer Service</a></li>
      </ul></li>
    </ul>
  </div>"""


def _live_search_row(headline: str, doc_id: str, source: str, date: str = TODAY) -> str:
    """A live-shaped results row: Factiva's own enHeadline class, with the
    source rendered as its own link alongside the metadata."""
    return f"""
      <tr class="headline-row">
        <td><a class="enHeadline" href="/ha/default.aspx?an={doc_id}">{headline}</a></td>
        <td class="leadFields">
          <span>{date}</span>
          <a href="/sources/{doc_id[:4]}">{source}</a>
          <span>842 words</span>
        </td>
      </tr>"""


def live_search_results(rows: str = "") -> str:
    """Search results in the live page's shape: navigation chrome around a
    table of enHeadline rows that name their source in a sibling link."""
    body = rows or (
        _live_search_row(
            "Dollar Firms After US Rate Decision as Investors Reassess",
            "FTFT000020260727ek7r0301f",
            "Financial Times",
        )
        + _live_search_row(
            "Eurozone Factory Output Contracts at Fastest Pace in a Year",
            "FTFT000020260727ek7r0302g",
            "Financial Times",
        )
        + _live_search_row(
            "Treasury Auction Draws Solid Demand, Traders Say",
            "DJDN000020260727ek7r0401i",
            "Dow Jones Newswires",
        )
    )
    return _page(
        "Factiva",
        f'{_LIVE_SEARCH_CHROME}<table class="headlines">{body}</table>',
    )


def live_newsstand_row(headline: str, doc_id: str, source: str) -> str:
    """A live Newsstand/View-All row: the heading carries the headline class,
    the anchor opens the article, and a span names the source publication."""
    return f"""
      <li class="dj_entry publication article dj_en">
        <div class="article-wrap">
          <h4 class="article-headline">
            <a class="article-view-trigger" href="#" id="{doc_id}">{headline}</a>
          </h4>
          <span class="article-source source-clickable">{source}</span>
          <span class="article-date">27 July 2026</span>
        </div>
      </li>"""


_SOURCE_ID_PREFIXES = {
    "The New York Times": "NYTF",
    "The Washington Post": "WP",
    "The Wall Street Journal": "WSJO",
    "Financial Times": "FTFT",
}


def live_view_all(source: str = "The New York Times", count: int = 3) -> str:
    """A View All results page in the live shape, whose rows name their
    publication — the signal that tells a paper's own results from another's.

    Accession ids carry the matching publisher prefix, as they do live —
    a row whose printed name and id prefix disagree is a conflict and is
    deliberately never kept."""
    prefix = _SOURCE_ID_PREFIXES.get(source, "NYTF")
    rows = "".join(
        live_newsstand_row(
            f"{source} Story Number {index + 1} About Something Consequential",
            f"{prefix}00002026072{index}em7q000{index}z",
            source,
        )
        for index in range(count)
    )
    return _page(
        "Factiva",
        f'<div class="dj_headlineListContainer"><ul class="article-list">{rows}</ul></div>',
    )


def live_view_all_mixed() -> str:
    """A View All page holding more than one publication's rows, some of
    which name no source at all — the live shape that leaked ten articles
    into the Washington Post after the obvious foreign rows were dropped."""
    rows = (
        live_newsstand_row(
            "Post Reporters Trace the Money Behind the Bid",
            "WPOS000020260727em7r0001a",
            "The Washington Post",
        )
        + live_newsstand_row(
            "Stockpile Fears Defer Attacks Against Iran",
            "NYTF000020260726em7q00054",
            "The New York Times",
        )
        + """
      <li class="dj_entry publication article dj_en">
        <div class="article-wrap">
          <h4 class="article-headline">
            <a class="article-view-trigger" href="#"
               id="J000000020260727em7r0001j">United Approached Delta About a Merger</a>
          </h4>
          <span class="article-date">27 July 2026</span>
        </div>
      </li>"""
    )
    return _page(
        "Factiva",
        f'<div class="dj_headlineListContainer"><ul class="article-list">{rows}</ul></div>',
    )


def search_results_unrestricted() -> str:
    """What a *silently failed* source restriction looks like: mostly sources
    this app does not collect, with a little genuine FT mixed in."""
    return search_results(
        _search_row(
            "Treasury Auction Draws Solid Demand, Traders Say",
            "DJDN000020260727ek7r0401i",
            "Dow Jones Newswires",
        )
        + _search_row(
            "Dollar Firms After US Rate Decision as Investors Reassess",
            "FTFT000020260727ek7r0301f",
            "Financial Times",
        )
        + _search_row(
            "Barron's Roundtable: Where the Value Is Now",
            "BARR000020260727ek7r0402j",
            "Barron's",
        )
        + _search_row(
            "Markets Wrap: Equities Close Mixed on Rate Path",
            "MKTW000020260727ek7r0403k",
            "MarketWatch",
        )
    )


def search_results_unattributed() -> str:
    """Results whose rows name no publication at all — nothing may be kept."""
    return _page(
        "Factiva Search Results",
        '<h1>Search Results</h1><ul class="hdl-list">'
        + _listing(
            "Dollar Firms After US Rate Decision as Investors Reassess", "XXXX00002026072701"
        )
        + _listing("Eurozone Factory Output Contracts at Fastest Pace", "XXXX00002026072702")
        + "</ul>",
    )


def article(
    headline: str = "Federal Reserve Holds Benchmark Rate Steady for Fifth Meeting",
    doc_id: str = "WSJO000020260727ek7r0001s",
    section: str = "Front Page",
    byline: str = "Jane Reporter",
    paragraphs: int = 6,
) -> str:
    return _page(
        headline,
        f"""
  <div id="articleContent">
    <h1>{headline}</h1>
    <div class="art-meta">
      By {byline}<br>
      Section: {section}<br>
      Published: {TODAY}<br>
      1,024 words
    </div>
    {_body(paragraphs)}
    <p>Document {doc_id}</p>
    <p>(c) 2026 Synthetic Publisher Inc. All rights reserved.</p>
  </div>
  <div id="related">
    <h4>Related Results</h4>
    <ul><li><a href="/ha/default.aspx?an=WSJO000020260727ek7r0009a">Another synthetic headline</a></li></ul>
  </div>
  <div id="tools"><a href="#print">Print</a><a href="#save">Save to List</a></div>""",
    )


def article_modal(
    headline: str = "Regional Lender Agrees to Sixteen Billion Dollar Merger",
    doc_id: str = "J000000020260727em7r0001j",
    source: str = "The Wall Street Journal",
    paragraphs: int = 8,
    behind: str | None = None,
) -> str:
    """The Newsstand with the article popup open on top of it.

    Mirrors the live shape the DOM probe reported: clicking a headline
    trigger opens div#divArticlePopup > #dj_modal-article-wrap >
    #dj_modal-article (SimpleModal), holding the full text as <p> children,
    while the Newsstand columns stay in the DOM behind it. The modal names
    its own publication in a dj_article_sn element. All text is invented.
    """
    modal = f"""
  <div id="divArticlePopup__djoverlay"></div>
  <div id="divArticlePopup">
    <div id="dj_modal-article-wrap">
      <div id="dj_modal-article" class="simplemodal-data">
        <a class="modalCloseImg" href="#" title="Close"></a>
        <div class="art-headline">{headline}</div>
        <div class="dj_article_sn dj_article_section">{source}</div>
        <p>By Jane Reporter and Alex Writer</p>
        <p>{TODAY}, 842 words, English, A1</p>
        <p>Copyright 2026 Synthetic Publisher Inc. All Rights Reserved.</p>
        {_body(paragraphs)}
        <p>Document {doc_id}</p>
      </div>
    </div>
  </div>"""
    background = behind if behind is not None else live_unlabeled_newsstand()
    return background.replace("</body>", f"{modal}</body>")


def article_modal_div_body(
    doc_id: str = "WAPO000020260727ek7r0201d",
    source: str = "The Washington Post",
    paragraphs: int = 8,
) -> str:
    """A popup whose body paragraphs are <div> blocks, not <p>.

    Live run 18:28: one paper's popup filled with article text yet parsed as
    "not an article" because it held almost no <p> elements — block
    boundaries, not tag names, must decide.
    """
    body = "\n".join(
        f'<div class="art-para">{_SENTENCE * 3} Block {i + 1} adds detail for testing.</div>'
        for i in range(paragraphs)
    )
    modal = f"""
  <div id="divArticlePopup">
    <div id="dj_modal-article" class="simplemodal-data">
      <div class="art-headline">Rate Decision Prolongs Squeeze on Household Borrowers</div>
      <div class="dj_article_sn dj_article_section">{source}</div>
      <div>By Jane Reporter</div>
      <div>{TODAY}, 842 words, English, A1</div>
      {body}
      <div>Document {doc_id}</div>
    </div>
  </div>"""
    return live_unlabeled_newsstand().replace("</body>", f"{modal}</body>")


def article_frameset_shell() -> str:
    """The classic Factiva article view: a frameset whose top document holds
    no text at all — the article lives in a child frame (live run 19:01:
    navigations to /du/article.aspx that parsed to 0 words)."""
    return (
        "<!DOCTYPE html><html><head><title>Factiva</title></head>"
        '<frameset rows="*"><frame name="article" src="/du/articleframe.aspx"></frameset>'
        "</html>"
    )


def article_modal_loading(behind: str | None = None) -> str:
    """The popup open but not yet filled — must still read as a Newsstand."""
    modal = """
  <div id="divArticlePopup"><div id="dj_modal-article" class="simplemodal-data">
    <p>Loading...</p>
  </div></div>"""
    background = behind if behind is not None else live_unlabeled_newsstand()
    return background.replace("</body>", f"{modal}</body>")


_LEAD = (
    "Synthetic regulators signalled on Tuesday that a long-running review of the "
    "fictional payments market would conclude before the end of the quarter, a "
    "step analysts said could reshape how the two largest providers compete."
)  # ~40 words, the size of the FT leads that extracted alone (live 2026-09-28)


def _ft_meta(announced: int = 842) -> str:
    return f"""<div class="art-meta">
      By Jane Reporter<br>
      {TODAY}<br>
      {announced} words<br>
      Financial Times
    </div>"""


def article_lead_container_then_body(doc_id: str = "FTFTA00020260727em7r0001f") -> str:
    """A container holding only headline + lead, the body in a container a
    LATER selector matches. The first-match rule read 40 words and stopped."""
    return _page(
        "Factiva",
        f"""
  <div id="article">
    <h1>Payments Review Nears Its Conclusion</h1>
    {_ft_meta()}
    <p>{_LEAD}</p>
  </div>
  <div class="articleBody">
    {_body(6)}
    <p>Document {doc_id}</p>
  </div>""",
    )


def article_lead_p_body_blocks(doc_id: str = "FTFTA00020260727em7r0002f") -> str:
    """The lead is a <p>; the body is drawn as <div> blocks in the same
    container. <p>-only extraction kept the lead and nothing else."""
    blocks = "\n".join(
        f'<div class="para">{_SENTENCE * 3} Block {i + 1} adds detail for testing.</div>'
        for i in range(6)
    )
    return _page(
        "Factiva",
        f"""
  <div id="articleContent">
    <h1>Payments Review Nears Its Conclusion</h1>
    {_ft_meta()}
    <p>{_LEAD}</p>
    {blocks}
    <div>Document {doc_id}</div>
  </div>""",
    )


def article_lead_container_body_outside(doc_id: str = "FTFTA00020260727em7r0003f") -> str:
    """The only container holds the lead; the body paragraphs follow it in
    the page flow, outside any recognised container. The flow carries the
    full text the page announces (~810 of 842 words): a page-flow read must
    hold most of an announced length to be accepted."""
    return _page(
        "Factiva",
        f"""
  <div id="article">
    <h1>Payments Review Nears Its Conclusion</h1>
    {_ft_meta()}
    <p>{_LEAD}</p>
  </div>
  {_body(11)}
  <p>Document {doc_id}</p>""",
    )


def article_lead_only(announced: int = 842) -> str:
    """A view that really holds only the lead, while announcing a
    full-length article — must still be rejected, and say so."""
    return _page(
        "Factiva",
        f"""
  <div id="article">
    <h1>Payments Review Nears Its Conclusion</h1>
    {_ft_meta(announced)}
    <p>{_LEAD}</p>
  </div>
  <div id="related"><p>Related coverage is listed below for convenience.</p></div>""",
    )


# Invented site chrome: legal notices, navigation and related-coverage blurbs
# long enough (>=15 words each) to pass a paragraph-length filter.
_LEGAL_TEXT = (
    "Use of this synthetic service is subject to the subscriber agreement, the "
    "privacy notice and the copyright terms that govern every licensed document. "
)
_RELATED_TEXT = (
    "Readers of this synthetic story also viewed coverage of regional lenders, "
    "payments regulation and the quarterly outlook for card networks this week. "
)


def article_lead_with_page_chrome(announced: int | None = 842) -> str:
    """A lead-only view whose page flow is padded with nav, footer, aside and
    related-content paragraphs — chrome that once reached the 120-word floor."""
    meta = _ft_meta(announced) if announced else ""
    return _page(
        "Factiva",
        f"""
  <nav><p>{_RELATED_TEXT}</p><p>{_LEGAL_TEXT}</p></nav>
  <header><p>{_LEGAL_TEXT}</p></header>
  <div id="article">
    <h1>Payments Review Nears Its Conclusion</h1>
    {meta}
    <p>{_LEAD}</p>
  </div>
  <aside><p>{_RELATED_TEXT}</p><p>{_RELATED_TEXT} More picks follow below.</p></aside>
  <div class="relatedArticles"><p>{_RELATED_TEXT} Further reading.</p></div>
  <footer><p>{_LEGAL_TEXT}</p><p>{_LEGAL_TEXT} All rights reserved.</p></footer>""",
    )


def article_lead_with_unmarked_legal(announced: int = 842) -> str:
    """A lead-only view followed by legal text in plain, unmarked divs: the
    page announces a full article, and three notices are not 60% of it."""
    notices = "\n".join(f"<div><p>{_LEGAL_TEXT * 2} Notice {i}.</p></div>" for i in range(3))
    return _page(
        "Factiva",
        f"""
  <div id="article">
    <h1>Payments Review Nears Its Conclusion</h1>
    {_ft_meta(announced)}
    <p>{_LEAD}</p>
  </div>
  {notices}""",
    )


def article_terms_frame(paragraphs: int = 12) -> str:
    """A frame of the article viewer that holds legal/related boilerplate —
    longer than the article itself, and parseable as an 'article'."""
    body = "\n".join(
        f"<p>{_LEGAL_TEXT * 3} Clause {i + 1} applies to every licensed document.</p>"
        for i in range(paragraphs)
    )
    return _page(
        "Factiva",
        f"""
  <div id="articleContent">
    <h1>Terms of Use and Related Coverage</h1>
    {body}
  </div>""",
    )


def ezproxy_article_mentioning(paragraph: str, doc_id: str = "FTFTA00020260727em7r0005f") -> str:
    """A proxied article (EZproxy's utexas host in a script) whose synthetic
    story text carries ``paragraph``."""
    return _page(
        "Factiva",
        f"""
  <script>var proxyHost = "global-factiva-com.ezproxy.lib.utexas.edu";</script>
  <div id="articleContent">
    <h1>Payments Review Nears Its Conclusion</h1>
    {_ft_meta()}
    <p>{paragraph}</p>
    {_body(5)}
    <p>Document {doc_id}</p>
  </div>""",
    )


def ezproxy_article_mentioning_duopoly(doc_id: str = "FTFTA00020260727em7r0004f") -> str:
    """A proxied article: EZproxy's rewritten script names the utexas host,
    and the (synthetic) story discusses a 'duopoly'. Neither is a sign-in."""
    duopoly = (
        "<p>Analysts said the review could loosen the duopoly that two synthetic "
        "providers hold over card acceptance, though both firms disputed the "
        "characterisation in written submissions to the regulator.</p>"
    )
    return _page(
        "Factiva",
        f"""
  <script>var proxyHost = "global-factiva-com.ezproxy.lib.utexas.edu";</script>
  <div id="articleContent">
    <h1>Payments Review Nears Its Conclusion</h1>
    {_ft_meta()}
    {duopoly}
    {_body(5)}
    <p>Document {doc_id}</p>
  </div>""",
    )


def article_truncated() -> str:
    return _page(
        "Preview",
        """
  <div id="articleContent">
    <h1>Markets Steady After Policy Statement</h1>
    <p>The opening paragraph of this synthetic article appears in preview form only.</p>
    <p>Subscribe to read the full article. To continue reading, sign in with your account.</p>
  </div>""",
    )


def article_media_only() -> str:
    return _page(
        "Video",
        """
  <div id="articleContent">
    <h1>Watch: Market Reaction Explained</h1>
    <video src="/media/clip.mp4"></video>
    <p>Video segment. Transcript unavailable.</p>
  </div>""",
    )


# --- UT Libraries / EZproxy flow fixtures ---------------------------------

UT_ENTRY_URL = "https://guides.lib.utexas.edu/db/144"
EZPROXY_FACTIVA_HOME_URL = "https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Index"
EZPROXY_LOGIN_URL = "https://ezproxy.lib.utexas.edu/login?url=https://snapshot.factiva.com"
UT_SSO_URL = "https://login.utexas.edu/login"
# What an expired proxy session ACTUALLY produced live (2026-08-04): EZproxy
# serves its sign-in from the `login.` host and keeps the requested path, so
# neither "/login" nor "/menu" appears anywhere in the URL.
EZPROXY_LOGIN_HOST_URL = "https://login.ezproxy.lib.utexas.edu/Pages/Index"


def ut_database_page() -> str:
    """UT Libraries database page (guides.lib.utexas.edu/db/144) with the
    Factiva access link plus unrelated navigation links."""
    return _page(
        "Factiva - Databases - UT Libraries",
        """
  <nav><a href="/">Library Home</a><a href="/db">All Databases</a>
       <a href="/help">Ask a Librarian</a></nav>
  <main>
    <h1>Factiva</h1>
    <p>Full-text global news and business information from Dow Jones,
       including major newspapers and newswires.</p>
    <a class="db-access" href="https://ezproxy.lib.utexas.edu/login?url=https://snapshot.factiva.com/Pages/Index"
       aria-label="Access Factiva">Access Factiva</a>
    <ul class="related">
      <li><a href="/db/145">Nexis Uni</a></li>
      <li><a href="/db/146">ProQuest Newsstream</a></li>
    </ul>
    <p><a href="/subjects/business">Business research guide</a></p>
  </main>""",
    )


def ezproxy_redirect_page() -> str:
    """EZproxy interstitial seen briefly during redirection."""
    return _page(
        "Redirecting",
        """<p>Redirecting to the resource. Please wait...</p>
        <noscript><a href="https://snapshot-factiva-com.ezproxy.lib.utexas.edu/Pages/Index">
        Continue</a></noscript>""",
    )


def factiva_home_page() -> str:
    """Authenticated Factiva home at /Pages/Index (snapshot UI).

    The modern shell renders its publication grid client-side, so on first
    paint there are no section dropdowns — classification must rely on the
    URL plus Factiva branding.
    """
    return _page(
        "Factiva",
        """
  <header><span class="brand">Factiva</span>
    <span class="dj">from Dow Jones</span>
    <a href="/Pages/Search">Search</a><a href="/Pages/Newsstand">Newsstand</a>
  </header>
  <main id="app-root">
    <h1>Welcome to Factiva</h1>
    <section aria-label="Newsstand"><p>Loading your newsstand...</p></section>
  </main>""",
    )


def ut_sso_login_page() -> str:
    """UT EID sign-in page — what an expired EZproxy session redirects to."""
    return _page(
        "UT EID Sign In",
        """<h1>UT EID Sign In</h1>
        <form>
          <label for="eid">UT EID</label><input id="eid" name="eid">
          <label for="pw">Password</label><input id="pw" type="password" name="password">
          <button type="submit">Sign In</button>
        </form>
        <p>After signing in you will be prompted by Duo Security.</p>""",
    )


def live_shape_newsstand() -> str:
    """Newsstand matching the *shape* of the live Factiva UI.

    Mirrors what the DOM probe reported from the real page: columns keyed by
    ``module-col-newsstand-*`` classes, `27-Jul-2026` date options, headlines
    in <h4> with `archive.newsarticle.<accession>` hrefs, and the publication
    identified by a logo's alt text rather than visible text. All headlines
    and identifiers below are invented.
    """

    def column(
        pub_alt: str, sections: list[str], dates: list[str], items: list[tuple[str, str]]
    ) -> str:
        section_options = "\n".join(f"<option>{s}</option>" for s in sections)
        date_options = "\n".join(f"<option>{d}</option>" for d in dates)
        headlines = "\n".join(
            f"""<li class="hdl">
                  <h4><a href="archive.newsarticle.{doc_id}">{headline}</a></h4>
                </li>"""
            for headline, doc_id in items
        )
        return f"""
        <div class="module-col newsstand-column">
          <div class="module-col-header">
            <img class="pub-logo" src="/images/logo.png" alt="{pub_alt}">
          </div>
          <select class="module-col-newsstand-sections">{section_options}</select>
          <select class="module-col-newsstand-section-dates">{date_options}</select>
          <ul class="hdl-list">{headlines}</ul>
        </div>"""

    columns = [
        column(
            "The Wall Street Journal",
            ["Business & Finance", "Front Page", "Heard On The Street", "Worldwide"],
            ["27-Jul-2026", "25-Jul-2026", "24-Jul-2026"],
            [
                (
                    "Regional Lender Agrees to Sixteen Billion Dollar Merger",
                    "J000000020260727em7r0001j",
                ),
                ("Chip Suppliers Warn of Grid Constraints", "WSJO000020260727ek7r0003u"),
            ],
        ),
        column(
            "The New York Times",
            ["Business/Financial Desk", "Foreign Desk", "Front Page", "Book Review"],
            ["26-Jul-2026", "25-Jul-2026"],
            [
                (
                    "Central Bank Keeps Rates Unchanged Amid Mixed Signals",
                    "NYTF000020260726ek7r0101a",
                )
            ],
        ),
        column(
            "The Washington Post",
            ["A Section", "Business", "Front Page", "Metro", "Style"],
            ["27-Jul-2026", "26-Jul-2026"],
            [
                (
                    "Rate Decision Prolongs Squeeze on Household Borrowers",
                    "WAPO000020260727ek7r0201d",
                )
            ],
        ),
    ]
    return _page(
        "Factiva",
        f"""
  <div id="chrome"><a href="/sb/SimpleSearch.aspx">Home</a>
       <a href="/sb/default.aspx">Search</a>
       <a href="/ht/default.aspx">Alerts</a></div>
  <h3>Newsstand: US</h3>
  <div id="np-grid">{"".join(columns)}</div>
  <h3>Recent Headlines</h3>
  <ul><li><h4><a href="archive.newsarticle.RTRS00002026072700aa1">12:52 Wire item headline</a></h4>
      <span class="article-source source-clickable">Financial Times</span></li></ul>""",
    )


def live_unlabeled_newsstand() -> str:
    """The live Newsstand as the DOM probe actually found it.

    Columns carry **no readable publication label at all** — no heading, no
    logo alt text, no title attribute. Only the section dropdown vocabulary
    distinguishes the papers. Section option lists mirror the real ones;
    headlines are invented.
    """

    def column(sections: list[str], dates: list[str], items: list[tuple[str, str]]) -> str:
        section_options = "\n".join(f"<option>{s}</option>" for s in sections)
        date_options = "\n".join(f"<option>{d}</option>" for d in dates)
        headlines = "\n".join(
            f'<li class="hdl"><h4><a href="archive.newsarticle.{doc_id}">{headline}</a></h4></li>'
            for headline, doc_id in items
        )
        # The live "View All" is a JS handler, not a navigable URL.
        return f"""
        <div class="module-col">
          <select class="module-col-newsstand-sections">{section_options}</select>
          <select class="module-col-newsstand-section-dates">{date_options}</select>
          <ul class="hdl-list">{headlines}</ul>
          <a class="viewall" href="javascript:void(0);">View All</a>
        </div>"""

    columns = [
        column(
            [
                "Business & Finance",
                "Corrections & Amplifications",
                "Front Page",
                "Heard On The Street",
                "Worldwide",
            ],
            ["27-Jul-2026", "25-Jul-2026"],
            [
                (
                    "Regional Lender Agrees to Sixteen Billion Dollar Merger",
                    "J000000020260727em7r0001j",
                )
            ],
        ),
        column(
            [
                "Arts/Cultural Desk",
                "Book Review",
                "Business/Financial Desk",
                "Foreign Desk",
                "Front Page",
            ],
            ["26-Jul-2026", "25-Jul-2026"],
            [
                (
                    "Central Bank Keeps Rates Unchanged Amid Mixed Signals",
                    "NYTF000020260726ek7r0101a",
                )
            ],
        ),
        column(
            ["A Section", "Business", "Front Page", "Local Living", "Metro", "Style"],
            ["27-Jul-2026", "26-Jul-2026"],
            [
                (
                    "Rate Decision Prolongs Squeeze on Household Borrowers",
                    "WAPO000020260727ek7r0201d",
                )
            ],
        ),
    ]
    return _page(
        "Factiva",
        f"""
  <div id="chrome"><a href="/sb/SimpleSearch.aspx">Home</a>
       <a href="/sb/default.aspx">Search</a></div>
  <h3>Newsstand: US</h3>
  <div id="np-grid">{"".join(columns)}</div>
  <h3>Recent Headlines</h3>
  <ul><li><h4><a href="archive.newsarticle.RTRS00002026072700aa1">Wire item headline here</a></h4>
      <span class="article-source source-clickable">Financial Times</span></li></ul>""",
    )


def login_page() -> str:
    return _page(
        "Sign In",
        """<h1>Sign In to Factiva</h1>
        <form><label>Username</label><input name="username">
        <label>Password</label><input type="password" name="password">
        <button>Log In</button></form>
        <p>Your session has expired. Please log in to continue.</p>""",
    )


def sso_redirect_page() -> str:
    return _page(
        "UT Austin Authentication",
        """<h1>UT EID Single Sign-On</h1>
        <p>Sign in with your UT EID and password to continue to the library resource.</p>
        <p>You will be prompted by Duo Security for two-factor authentication.</p>
        <form><input name="eid"><input type="password" name="password"></form>""",
    )


def captcha_page() -> str:
    return _page(
        "Verification Required",
        """<h1>Please verify you are human</h1>
        <p>We detected unusual traffic from your network. Complete the CAPTCHA to continue.</p>""",
    )


def access_denied_page() -> str:
    return _page(
        "Access Denied",
        """<h1>Access Denied</h1>
        <p>Your account is not authorized to view this publication. No entitlement found.</p>""",
    )


def empty_edition_page() -> str:
    column = _column(
        "The Wall Street Journal",
        ["Front Page", "Business & Finance"],
        [TODAY],
        "",
        slug="wsj",
    )
    return _page(
        "Factiva Newsstand: US",
        f'<div id="np-grid">{column}</div><p>No articles are available for this edition.</p>',
    )


def changed_dom_page() -> str:
    """Unrecognizable structure — must report SOURCE_LAYOUT_CHANGED."""
    return _page(
        "Factiva",
        """<div id="app-root"><span>Loading workspace…</span></div>""",
    )


def article_with_duplicate_update() -> str:
    """An updated version of an earlier headline (same story, later time)."""
    return _page(
        "Factiva Newsstand: US",
        f"""<div id="np-grid">{
            _column(
                "The Wall Street Journal",
                ["Front Page"],
                [TODAY],
                _listing(
                    "Federal Reserve Holds Benchmark Rate Steady for Fifth Meeting",
                    "WSJO000020260727ek7r0001s",
                )
                + _listing(
                    "Federal Reserve Holds Benchmark Rate Steady for Fifth Meeting",
                    "WSJO000020260727ek7r0001s",
                    date=TODAY,
                    words=1200,
                ),
                slug="wsj",
            )
        }</div>""",
    )
