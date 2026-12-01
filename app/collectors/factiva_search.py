"""Factiva source-restricted search — how the Financial Times is collected.

The FT is not one of the Newsstand columns on this account, so it is collected
the way a signed-in user would collect it: the Search Builder's free-text box
with a source restriction (``rst=``), limited to the last day and sorted
newest first.

Search results are not scoped to a single title, so attribution cannot be
assumed the way it can inside a Newsstand column. ``attribute_results``
therefore requires the page to *demonstrate* that the restriction worked
before any row is credited to the publication.

Everything in this module is pure: query construction and result filtering.
Browser interaction lives in ``factiva_browser``; orchestration in ``factiva``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field

from app.collectors.factiva_parser import ParsedListing

# Factiva source codes are short alphanumeric tokens. Anything else is not put
# into the query box — the search field is an input boundary like any other.
_CODE_RE = re.compile(r"^[a-z0-9]{2,12}$")

SEARCH_SECTION_LABEL = "Search"


def normalize_source_codes(raw: str | Sequence[str]) -> list[str]:
    """Accepted, de-duplicated source codes in the order given."""
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    codes: list[str] = []
    for item in items:
        code = (item or "").strip().lower()
        if _CODE_RE.match(code) and code not in codes:
            codes.append(code)
    return codes


def build_source_query(codes: str | Sequence[str]) -> str:
    """A Factiva free-text query restricted to the given sources.

    Returns "" when no code is usable — the caller must then report a
    configuration problem rather than running an unrestricted search.
    """
    accepted = normalize_source_codes(codes)
    return " or ".join(f"rst={code}" for code in accepted)


# Market-data pages the FT files as documents: price tables, index round-ups,
# currency boards. They are legitimately the FT's, but they are not reporting,
# and they crowd out articles in the per-day budget.
_DATA_PAGE_PHRASES = (
    "at a glance",
    "markets data",
    "ft.com/marketsdata",
    "world markets",
    "share prices",
    "exchange rates",
    "bond prices",
    "commodities prices",
    "unit trusts",
    "managed funds",
)


def is_data_page(headline: str) -> bool:
    """A price table or data board rather than a piece of journalism.

    Two signals: a known data-page phrase, or an all-capitals headline —
    broadsheets set headlines in title case, and the FT's data pages
    ("CURRENCIES", "WORLD MARKETS AT A GLANCE") in capitals.
    """
    cleaned = " ".join((headline or "").split())
    if not cleaned:
        return True
    lowered = cleaned.lower()
    if any(phrase in lowered for phrase in _DATA_PAGE_PHRASES):
        return True
    letters = [character for character in cleaned if character.isalpha()]
    if len(letters) < 4:
        return True
    upper = sum(1 for character in letters if character.isupper())
    return upper / len(letters) >= 0.85


def row_claim(item: ParsedListing) -> str:
    """Which publication a row itself claims: "", a key, or "conflict".

    Two independent signals, both from the row: the printed source name and
    the accession-number prefix (Factiva codes the publisher into every
    document id — J… is the WSJ, NYTF… the NYT, WP… the Post, FTFT…* the
    FT). The prefix is what catches a row whose source name simply did not
    render: an unlabeled combined page filed WSJ and WaPo stories under the
    NYT (live run 20:27) and only the cross-publication safety net caught
    it. Disagreeing signals mark the row "conflict" — never kept.
    """
    from app.collectors.factiva_config import publication_for_document_id

    label = item.source_label
    prefix = publication_for_document_id(item.document_id)
    claims = {claim for claim in (label, prefix) if claim}
    if not claims:
        return ""
    if len(claims) > 1:
        return "conflict"
    return claims.pop()


@dataclass
class ScopedPageOutcome:
    """What a page that *should* belong to one publication actually held."""

    kept: list[ParsedListing] = field(default_factory=list)
    foreign: int = 0
    wrong_publication: bool = False


def reject_foreign_rows(
    listings: Sequence[ParsedListing],
    publication_key: str,
) -> ScopedPageOutcome:
    """Keep only rows this page can honestly claim for ``publication_key``.

    A Newsstand column or View All page is scoped to one title *by
    construction*, so a row claiming nothing is normally just a row whose
    source did not render, and is kept.

    That allowance holds only while the page shows no sign of mixing. The
    moment one row claims a *different* publication, the page has proved it
    is not scoped after all — and an unclaimed row on it is as likely to
    belong to that other paper as to this one. So a mixed page keeps only
    rows that positively claim this publication.

    A row's claim is its printed source name and its accession-number
    prefix (see ``row_claim``). Every part of this rule came from a live
    incident: the Washington Post ingesting the New York Times' View All
    wholesale, ten unlabeled rows leaking on a mixed page, and an entirely
    unlabeled combined page filing WSJ/WaPo stories under the NYT.
    """
    claims = {id(item): row_claim(item) for item in listings}
    own = [item for item in listings if claims[id(item)] == publication_key]
    foreign = [item for item in listings if claims[id(item)] not in ("", publication_key)]
    unlabeled = [item for item in listings if not claims[id(item)]]

    if not foreign:
        kept = [*own, *unlabeled]
    else:
        kept = own  # the page is mixed; silence is no longer evidence
    # Restore the page's own ordering, which prominence depends on.
    keep_ids = {id(item) for item in kept}
    ordered = [item for item in listings if id(item) in keep_ids]
    return ScopedPageOutcome(
        kept=ordered,
        foreign=len(listings) - len(ordered),
        # Nothing left that claims this publication means we are on another
        # paper's page entirely, not looking at a few stray cross-listings.
        wrong_publication=bool(listings) and not own and bool(foreign),
    )


@dataclass
class AttributionOutcome:
    """What a results page proved about the publication of its rows."""

    kept: list[ParsedListing] = field(default_factory=list)
    own: int = 0  # rows this publication is named on
    foreign: int = 0  # rows naming a different known publication
    unlabeled: int = 0  # rows naming no publication we recognize
    rejected_reason: str = ""
    # The page carried no rows at all — nothing was attributed because there
    # was nothing to attribute. Reported separately from rows that could not
    # be credited, because the two are fixed differently.
    no_results: bool = False

    @property
    def dropped(self) -> int:
        return self.own + self.foreign + self.unlabeled - len(self.kept)


def attribute_results(
    listings: Sequence[ParsedListing],
    publication_key: str,
) -> AttributionOutcome:
    """Keep only the rows that *name* ``publication_key`` as their source.

    A row is credited to this publication when the row itself says so —
    by printed source name or by its accession-number prefix (see
    ``row_claim``) — and never otherwise. In particular a row claiming
    nothing is always dropped, even when every other row on the page
    belongs to this publication.

    That strictness is deliberate. Factiva indexes thousands of sources —
    newswires, sister titles, aggregators — and only the handful this app
    collects are recognized. A row from any of the rest is indistinguishable
    from a row whose source was simply not rendered, so "the page looks
    clean, keep the leftovers" would quietly credit wire copy to the
    Financial Times the first time a source restriction failed to apply.
    Losing a few genuine rows is recoverable; publishing another outlet's
    journalism under a masthead is not.
    """
    if not listings:
        # No rows is not an attribution verdict. Reporting it as one sent the
        # 2026-08-07 run looking for a broken source restriction when the
        # results page had simply not rendered yet.
        return AttributionOutcome(
            no_results=True,
            rejected_reason="the search results page carried no result rows",
        )

    claims = {id(item): row_claim(item) for item in listings}
    own = [item for item in listings if claims[id(item)] == publication_key]
    foreign = [item for item in listings if claims[id(item)] not in ("", publication_key)]
    unlabeled = [item for item in listings if not claims[id(item)]]

    outcome = AttributionOutcome(
        kept=own, own=len(own), foreign=len(foreign), unlabeled=len(unlabeled)
    )
    if own:
        return outcome
    if foreign:
        outcome.rejected_reason = (
            f"search returned {len(foreign)} row(s), none from this publication"
        )
    else:
        outcome.rejected_reason = (
            f"no result row named its publication ({len(unlabeled)} rows); "
            "refusing to attribute them without evidence"
        )
    return outcome
