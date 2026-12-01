"""Claude-driven candidate selection over Factiva listings.

Stage 2 of the two-stage ingestion: metadata-only listings go to Claude
(cheap model), which triages them; only the selected ones get full-text
retrieval. Selections cache per listing so a rerun costs nothing and a
partial run resumes without re-deciding.
"""

from __future__ import annotations

import hashlib
import logging

from sqlalchemy.orm import Session

from app.config import Settings
from app.domain.factiva import (
    DECISION_RANK,
    FactivaListing,
    ListingSelection,
    ListingSelectionBatch,
    SelectionDecision,
)
from app.llm.base import LLMProvider
from app.llm.cache import cache_get, cache_put, make_cache_key
from app.summarization import prompts
from app.summarization.batch import BatchOutcome, chunk_by_size, run_chunk_with_id_retry

logger = logging.getLogger(__name__)

TASK = "listing_selection"

# Decisions eligible for full-text retrieval, best first.
_INCLUDABLE = (
    SelectionDecision.MUST_INCLUDE,
    SelectionDecision.LIKELY_INCLUDE,
    SelectionDecision.OPTIONAL,
)


def listing_cache_key(listing: FactivaListing, model: str) -> str:
    """Identity of a listing for caching: document id when available, else a
    hash of publication + headline + date (stable across runs and batches)."""
    identity = (
        listing.factiva_document_id
        or hashlib.sha256(
            f"{listing.source_name}|{listing.headline}|{listing.published_date}".encode()
        ).hexdigest()
    )
    return make_cache_key(identity, TASK, model, prompts.LISTING_SELECTION_VERSION)


def _listing_block(listing: FactivaListing) -> str:
    return prompts.LISTING_BLOCK.format(
        listing_id=listing.listing_id,
        section=listing.section or "unknown",
        front_page=" | FRONT PAGE" if listing.front_page else "",
        headline=listing.headline,
        deck=f" | DECK: {listing.deck[:200]}" if listing.deck else "",
        byline=f" | BY: {listing.byline}" if listing.byline else "",
    )


async def select_listings(
    listings: list[FactivaListing],
    publication_display: str,
    edition_date: str,
    provider: LLMProvider,
    session: Session | None,
    settings: Settings,
) -> tuple[dict[str, ListingSelection], BatchOutcome]:
    """Triage listings in batches. Returns (listing_id -> selection, outcome)."""
    outcome = BatchOutcome()
    results: dict[str, ListingSelection] = {}
    model = provider.model_for(TASK)

    uncached: list[FactivaListing] = []
    for listing in listings:
        cached = (
            cache_get(session, listing_cache_key(listing, model), ListingSelection)
            if session is not None
            else None
        )
        if cached is not None:
            # The cached decision belongs to this listing regardless of the
            # id it carried in an earlier batch.
            results[listing.listing_id] = cached.model_copy(
                update={"listing_id": listing.listing_id}
            )
            provider.tracker.record_cache_hit()
            outcome.from_cache += 1
        else:
            uncached.append(listing)

    chunks = chunk_by_size(
        uncached,
        max(1, settings.factiva_listing_batch_size),
        max_words=100_000,  # listings are tiny; the count bound governs
        word_counter=lambda listing: len(listing.headline.split()) + 20,
    )

    for chunk in chunks:
        ids = [listing.listing_id for listing in chunk]
        by_id = {listing.listing_id: listing for listing in chunk}
        prompt = prompts.LISTING_SELECTION_PROMPT.format(
            publication=publication_display,
            edition_date=edition_date or "unknown",
            count=len(chunk),
            listings="\n".join(_listing_block(listing) for listing in chunk),
            ids=", ".join(ids),
        )
        parsed = await run_chunk_with_id_retry(
            provider,
            ListingSelectionBatch,
            prompts.LISTING_SELECTION_SYSTEM,
            prompt,
            expected_ids=ids,
            id_getter=lambda batch: [s.listing_id for s in batch.selections],
            max_tokens=min(8000, 220 * len(chunk) + 500),
            outcome=outcome,
            model=model,
        )
        if parsed is None:
            if outcome.unavailable_reason:
                break
            continue

        for selection in parsed.selections:
            listing = by_id[selection.listing_id]
            results[listing.listing_id] = selection
            if session is not None:
                cache_put(
                    session,
                    listing_cache_key(listing, model),
                    selection,
                    model=model,
                    task_type=TASK,
                    prompt_version=prompts.LISTING_SELECTION_VERSION,
                )
            outcome.completed += 1
        if session is not None:
            session.commit()  # batch-level durability for resume

    return results, outcome


def apply_selection(
    listings: list[FactivaListing],
    selections: dict[str, ListingSelection],
    settings: Settings,
    max_articles: int | None = None,
) -> list[FactivaListing]:
    """Pick the listings to retrieve in full, best first.

    Front-page must-include stories are always kept even when they fall
    outside finance. The cap is a ceiling, never a quota: when fewer
    important stories exist, fewer are returned.
    """
    if max_articles is None:
        max_articles = settings.factiva_max_selected_articles_per_publication
    max_articles = max(1, max_articles)

    scored: list[tuple[int, float, int, FactivaListing]] = []
    for listing in listings:
        selection = selections.get(listing.listing_id)
        if selection is None:
            continue
        if selection.decision not in _INCLUDABLE:
            continue
        if not selection.needs_full_text and selection.decision != SelectionDecision.MUST_INCLUDE:
            continue
        rank = DECISION_RANK.get(selection.decision.value, 3)
        scored.append((rank, -selection.importance, listing.position, listing))

    scored.sort(key=lambda item: (item[0], item[1], item[2]))
    chosen = [item[3] for item in scored[:max_articles]]

    # Never drop a front-page must-include story because of the cap.
    if len(scored) > max_articles:
        for rank, _, _, listing in scored[max_articles:]:
            selection = selections.get(listing.listing_id)
            if (
                rank == 0
                and listing.front_page
                and selection is not None
                and selection.decision == SelectionDecision.MUST_INCLUDE
                and listing not in chosen
            ):
                chosen.append(listing)

    # Representation quota: when the includable pool offers a front-page
    # story and a business/markets story, the selection must carry at least
    # one of each — a paper represented only by its softest picks
    # misrepresents its front page (AI review #3). Quotas are filled from the
    # *best-ranked* qualifying stories, never by relaxing the exclusions.
    def qualifies_business(listing: FactivaListing) -> bool:
        probe = (listing.section or "").lower()
        return any(t in probe for t in ("business", "financ", "market", "econom"))

    for predicate in (lambda item: item.front_page, qualifies_business):
        if any(predicate(listing) for listing in chosen):
            continue
        best = next((item[3] for item in scored if predicate(item[3])), None)
        if best is not None and best not in chosen:
            chosen.append(best)
    return chosen


# --- RSS candidate triage -------------------------------------------------
# The same editorial triage the Factiva papers get, applied to an RSS
# source's discovered candidates (metadata only, as always). NY Post used to
# bypass triage entirely — its uncurated top-of-feed mix is how a sports
# obituary out-competed the paper's own chip coverage (review #5).

# Feed leads read as front-page prominence for the representation quotas.
_RSS_FRONT_PAGE_PROMINENCE = 0.95


def _candidate_listing(candidate, position: int) -> FactivaListing:
    return FactivaListing(
        listing_id=f"L{position + 1}",
        publication_key=candidate.source_name,
        source_name=candidate.source_name,
        headline=candidate.headline,
        section=candidate.section,
        published_date=candidate.published_at.date() if candidate.published_at else None,
        byline=candidate.byline,
        publisher_url=candidate.url,
        position=position,
        front_page=candidate.prominence_score >= _RSS_FRONT_PAGE_PROMINENCE,
        is_opinion=candidate.article_type.value in ("opinion", "editorial"),
    )


async def select_rss_candidates(
    candidates: list,
    publication_display: str,
    provider: LLMProvider,
    session: Session | None,
    settings: Settings,
    cap: int,
) -> list:
    """Triage RSS candidates; return at most ``cap``, best first.

    On triage unavailability the caller falls back to its heuristic order —
    an LLM outage must never take the source down. When triage returns very
    few stories, the pool is topped up from the remaining *includable*
    decisions only (never from excluded sports/celebrity items) so a healthy
    source does not trip the minimum-articles publication gate.
    """
    listings = [_candidate_listing(c, i) for i, c in enumerate(candidates)]
    by_id = {listing.listing_id: c for listing, c in zip(listings, candidates, strict=True)}
    edition_date = next(
        (str(listing.published_date) for listing in listings if listing.published_date), ""
    )
    selections, outcome = await select_listings(
        listings, publication_display, edition_date, provider, session, settings
    )
    if outcome.unavailable_reason or not selections:
        raise RuntimeError(f"listing triage unavailable: {outcome.unavailable_reason or 'empty'}")

    chosen = apply_selection(listings, selections, settings, max_articles=cap)
    floor = min(settings.publish_min_articles_per_source, len(candidates), cap)
    if len(chosen) < floor:
        chosen_ids = {listing.listing_id for listing in chosen}
        backfill = sorted(
            (
                listing
                for listing in listings
                if listing.listing_id not in chosen_ids
                and (s := selections.get(listing.listing_id)) is not None
                and s.decision in _INCLUDABLE
            ),
            key=lambda listing: (
                DECISION_RANK.get(selections[listing.listing_id].decision.value, 3),
                -selections[listing.listing_id].importance,
                listing.position,
            ),
        )
        chosen += backfill[: floor - len(chosen)]
    return [by_id[listing.listing_id] for listing in chosen]
