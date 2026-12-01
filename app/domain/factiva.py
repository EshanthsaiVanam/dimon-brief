"""Domain models for Factiva ingestion.

A *listing* is metadata only — headline, section, date, links. Full article
text is fetched later and only for selected listings, so these models never
carry article bodies.
"""

from __future__ import annotations

from datetime import date as date_type
from enum import StrEnum

from pydantic import BaseModel, Field


class SelectionDecision(StrEnum):
    MUST_INCLUDE = "must_include"
    LIKELY_INCLUDE = "likely_include"
    OPTIONAL = "optional"
    EXCLUDE = "exclude"


# Ordering used when filling the per-publication budget.
DECISION_RANK: dict[str, int] = {
    SelectionDecision.MUST_INCLUDE.value: 0,
    SelectionDecision.LIKELY_INCLUDE.value: 1,
    SelectionDecision.OPTIONAL.value: 2,
    SelectionDecision.EXCLUDE.value: 3,
}


class FactivaListing(BaseModel):
    """One article listing discovered on a Newsstand or View-All page."""

    listing_id: str = ""  # stable internal id (assigned by the collector)
    publication_key: str  # wsj | nyt | wapo | ft
    source_name: str  # canonical DB source name (e.g. ny_times)
    headline: str
    section: str = ""
    published_date: date_type | None = None
    byline: str = ""
    deck: str = ""
    factiva_document_id: str = ""
    factiva_url: str = ""
    # The href exactly as the live page carried it (query parameters intact).
    # For opening the article only — the viewer may require the very
    # parameters ``factiva_url`` strips. Never stored, logged, or sent to
    # the LLM (selection sends headline/deck/byline/section only).
    factiva_open_url: str = ""
    publisher_url: str = ""
    position: int = 0
    front_page: bool = False
    is_opinion: bool = False
    # Read off a View All results page rather than the Newsstand column.
    # Such a row has no popup to click open; it is opened by its URL.
    via_view_all: bool = False

    def dedupe_keys(self) -> list[str]:
        """Stable identity keys, most reliable first.

        The headline key deliberately carries no date: Factiva lists the
        same story under *different accession ids* in a column and its View
        All (live run 20:27 — "United Approached Delta" as …0001j and
        …00013), and the rows' dates parse inconsistently, so a dated key
        left both copies alive. A run is scoped to one edition per paper,
        where one headline is one story.
        """
        keys: list[str] = []
        if self.factiva_document_id:
            keys.append(f"doc:{self.factiva_document_id.lower()}")
        if self.publisher_url:
            from app.normalization import normalize_url

            keys.append(f"url:{normalize_url(self.publisher_url)}")
        from app.normalization import normalize_headline

        keys.append(f"hl:{self.source_name}|{normalize_headline(self.headline)}")
        return keys


class ListingSelection(BaseModel):
    """Claude's decision for one listing (structured output item)."""

    listing_id: str
    decision: SelectionDecision = SelectionDecision.EXCLUDE
    importance: float = Field(default=0.0, ge=0.0, le=1.0)
    category: str = ""
    reason: str = ""
    event_group: str = ""
    needs_full_text: bool = True


class ListingSelectionBatch(BaseModel):
    selections: list[ListingSelection] = Field(default_factory=list)


class FactivaEditionInfo(BaseModel):
    """What the collector actually found for one publication."""

    publication_key: str
    display_name: str = ""
    edition_date: date_type | None = None
    # "newsstand" for a Newsstand column, "search" for a source-restricted
    # Search Builder query (the FT, which has no column on this account).
    collection_method: str = "newsstand"
    search_query: str = ""
    sections_found: list[str] = Field(default_factory=list)
    sections_missing: list[str] = Field(default_factory=list)
    listings_collected: int = 0
    listings_after_dedupe: int = 0
    articles_selected: int = 0
    articles_extracted: int = 0
    safe_error: str = ""
    # Factiva document ids of this publication's listings. A document id
    # belongs to exactly one article in one publication, so the same id under
    # two publications proves one paper's articles were read as another's.
    document_ids: list[str] = Field(default_factory=list)
    # A few headlines, so a run report can be eyeballed for plausibility.
    sample_headlines: list[str] = Field(default_factory=list)
    # Top stories NOT selected, with the reason ("exclude" decision, over
    # capacity, ...) — the selection-quality diagnostic the run report shows.
    excluded_samples: list[str] = Field(default_factory=list)
    # document id -> headline, so a reported overlap can be read directly:
    # the same headline under two papers is contamination, different
    # headlines under one id means the id itself is not unique.
    document_headlines: dict[str, str] = Field(default_factory=dict)
    # Listings found per section, to show where a collection thinned out.
    section_counts: dict[str, int] = Field(default_factory=dict)


class FactivaRunStats(BaseModel):
    """Run-level Factiva stats surfaced on the dashboard (all nonsecret)."""

    connected: bool = False
    start_url_reachable: bool = False
    editions: list[FactivaEditionInfo] = Field(default_factory=list)
    safe_error: str = ""
    # Every sign-in step auto-recovery took, in order, whether it SUCCEEDED or
    # failed. Previously only failures said anything, and only inside a source
    # error message, so a morning that recovered silently looked identical to
    # one that never needed to (2026-08-24). Generated by our own code: step
    # names only, never URLs or credentials.
    auth_trace: list[str] = Field(default_factory=list)

    def shared_documents(self) -> list[tuple[str, str, int]]:
        """(publication A, publication B, count) for documents claimed by both.

        The daily brief's whole premise is that five publications are five
        independent voices, so an article read as two papers' work would
        corrupt the framing comparison invisibly. A Factiva document id is
        unique to one article in one publication, which makes this an exact
        test rather than a heuristic.
        """
        overlaps: list[tuple[str, str, int]] = []
        editions = [e for e in self.editions if e.document_ids]
        for index, first in enumerate(editions):
            for second in editions[index + 1 :]:
                shared = {d.lower() for d in first.document_ids} & {
                    d.lower() for d in second.document_ids
                }
                if shared:
                    overlaps.append((first.publication_key, second.publication_key, len(shared)))
        return overlaps

    def shared_document_examples(
        self, first_key: str, second_key: str, limit: int = 3
    ) -> list[tuple[str, str, str]]:
        """(document id, headline under A, headline under B) for shared ids.

        This is what tells the two explanations apart. The same headline
        under both papers means one paper's articles were read as the
        other's. Different headlines under one id means the id is not
        actually unique, and the overlap is an artefact of how ids are read.
        """
        first = next((e for e in self.editions if e.publication_key == first_key), None)
        second = next((e for e in self.editions if e.publication_key == second_key), None)
        if first is None or second is None:
            return []
        lowered = {key.lower(): value for key, value in second.document_headlines.items()}
        examples: list[tuple[str, str, str]] = []
        for document_id, headline in first.document_headlines.items():
            other = lowered.get(document_id.lower())
            if other is not None:
                examples.append((document_id, headline, other))
            if len(examples) >= limit:
                break
        return examples

    @property
    def total_listings(self) -> int:
        return sum(e.listings_after_dedupe for e in self.editions)

    @property
    def total_selected(self) -> int:
        return sum(e.articles_selected for e in self.editions)

    @property
    def total_extracted(self) -> int:
        return sum(e.articles_extracted for e in self.editions)
