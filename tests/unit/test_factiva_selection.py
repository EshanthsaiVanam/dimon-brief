"""Claude listing selection: schema validation, ID mapping, caching, budget."""

from __future__ import annotations

import json
from datetime import date

from sqlalchemy import func
from sqlalchemy import select as sa_select

from app.database.engine import session_scope
from app.database.models import LLMCacheEntry
from app.domain.factiva import FactivaListing, ListingSelection, SelectionDecision
from app.llm.base import LLMProvider, TokenUsage
from app.summarization.selection import apply_selection, select_listings
from tests.conftest import make_claude_settings

EDITION = date(2026, 7, 27)


def make_listings(count: int, front_page_count: int = 0) -> list[FactivaListing]:
    listings = []
    for i in range(count):
        listings.append(
            FactivaListing(
                listing_id=f"L{i + 1}",
                publication_key="wsj",
                source_name="wsj",
                headline=f"Synthetic headline number {i + 1}",
                section="Front Page" if i < front_page_count else "Business & Finance",
                published_date=EDITION,
                factiva_document_id=f"DOC{i + 1:04d}",
                position=i,
                front_page=i < front_page_count,
            )
        )
    return listings


class ScriptedSelector(LLMProvider):
    """Returns a scripted decision list; can emit malformed ID sets."""

    name = "scripted-selector"
    model = "stub"

    def __init__(self, mode: str = "all_include") -> None:
        super().__init__()
        self.mode = mode
        self.calls = 0
        self.models_used: list[str | None] = []

    def model_for(self, task: str) -> str:
        return "sonnet" if task == "listing_selection" else self.model

    async def _complete_text(
        self,
        system: str,
        prompt: str,
        max_tokens: int,
        schema_json: str | None = None,
        model: str | None = None,
    ) -> tuple[str, TokenUsage]:
        import re

        self.calls += 1
        self.models_used.append(model)
        ids = list(dict.fromkeys(re.findall(r"LISTING_ID: (\w+)", prompt)))
        if self.mode == "missing_id" and self.calls == 1:
            ids = ids[:-1]
        elif self.mode == "duplicate_id" and self.calls == 1:
            ids = [*ids, ids[0]]
        elif self.mode == "unknown_id" and self.calls == 1:
            ids = [*ids, "L999"]
        selections = [
            {
                "listing_id": listing_id,
                "decision": "must_include",
                "importance": 0.9,
                "category": "markets",
                "reason": "synthetic",
                "needs_full_text": True,
            }
            for listing_id in ids
        ]
        return json.dumps({"selections": selections}), TokenUsage(10, 5)


class TestSelectionBatching:
    async def test_batches_respect_configured_size(self, app_settings):
        provider = ScriptedSelector()
        settings = make_claude_settings("claude", factiva_listing_batch_size=5)
        listings = make_listings(12)
        with session_scope() as session:
            selections, outcome = await select_listings(
                listings, "Wall Street Journal", "2026-07-27", provider, session, settings
            )
        assert len(selections) == 12
        assert provider.calls == 3  # 5 + 5 + 2
        assert outcome.completed == 12

    async def test_uses_selection_model(self, app_settings):
        provider = ScriptedSelector()
        settings = make_claude_settings("claude")
        with session_scope() as session:
            await select_listings(
                make_listings(3), "WSJ", "2026-07-27", provider, session, settings
            )
        assert provider.models_used == ["sonnet"]

    async def test_cached_listings_skip_claude(self, app_settings):
        settings = make_claude_settings("claude")
        listings = make_listings(6)
        first = ScriptedSelector()
        with session_scope() as session:
            await select_listings(listings, "WSJ", "2026-07-27", first, session, settings)
        second = ScriptedSelector()
        with session_scope() as session:
            selections, outcome = await select_listings(
                listings, "WSJ", "2026-07-27", second, session, settings
            )
        assert len(selections) == 6
        assert second.calls == 0
        assert outcome.from_cache == 6

    async def test_cache_survives_listing_id_reassignment(self, app_settings):
        """Listing ids are per-batch labels; caching keys on document id."""
        settings = make_claude_settings("claude")
        listings = make_listings(4)
        with session_scope() as session:
            await select_listings(
                listings, "WSJ", "2026-07-27", ScriptedSelector(), session, settings
            )
        relabeled = make_listings(4)
        for index, listing in enumerate(relabeled):
            listing.listing_id = f"X{index + 1}"
        provider = ScriptedSelector()
        with session_scope() as session:
            selections, _ = await select_listings(
                relabeled, "WSJ", "2026-07-27", provider, session, settings
            )
        assert provider.calls == 0
        assert set(selections) == {"X1", "X2", "X3", "X4"}

    async def test_no_duplicate_cache_rows(self, app_settings):
        settings = make_claude_settings("claude")
        listings = make_listings(3)
        for _ in range(2):
            with session_scope() as session:
                await select_listings(
                    listings, "WSJ", "2026-07-27", ScriptedSelector(), session, settings
                )
        with session_scope() as session:
            count = session.scalar(
                sa_select(func.count(LLMCacheEntry.cache_key)).where(
                    LLMCacheEntry.task_type == "listing_selection"
                )
            )
        assert count == 3


class TestSelectionValidation:
    async def test_missing_id_triggers_retry(self, app_settings):
        provider = ScriptedSelector(mode="missing_id")
        settings = make_claude_settings("claude")
        with session_scope() as session:
            selections, _ = await select_listings(
                make_listings(4), "WSJ", "2026-07-27", provider, session, settings
            )
        assert provider.calls == 2  # first response rejected, retry accepted
        assert len(selections) == 4

    async def test_duplicate_id_rejected(self, app_settings):
        provider = ScriptedSelector(mode="duplicate_id")
        settings = make_claude_settings("claude")
        with session_scope() as session:
            selections, _ = await select_listings(
                make_listings(3), "WSJ", "2026-07-27", provider, session, settings
            )
        assert provider.calls == 2
        assert len(selections) == 3

    async def test_unknown_id_rejected(self, app_settings):
        provider = ScriptedSelector(mode="unknown_id")
        settings = make_claude_settings("claude")
        with session_scope() as session:
            selections, _ = await select_listings(
                make_listings(3), "WSJ", "2026-07-27", provider, session, settings
            )
        assert provider.calls == 2
        assert "L999" not in selections

    async def test_provider_unavailable_returns_partial(self, app_settings):
        from app.llm.claude_errors import ClaudeCLIError, ClaudeErrorCategory

        class LimitedProvider(ScriptedSelector):
            async def _complete_text(self, *a, **k):
                raise ClaudeCLIError(
                    ClaudeErrorCategory.CLAUDE_USAGE_LIMIT_REACHED, "usage limit reached"
                )

        settings = make_claude_settings("claude")
        with session_scope() as session:
            selections, outcome = await select_listings(
                make_listings(4), "WSJ", "2026-07-27", LimitedProvider(), session, settings
            )
        assert selections == {}
        assert outcome.unavailable_reason


class TestApplySelection:
    def _selections(self, listings, decisions):
        return {
            listing.listing_id: ListingSelection(
                listing_id=listing.listing_id,
                decision=decision,
                importance=importance,
            )
            for listing, (decision, importance) in zip(listings, decisions, strict=True)
        }

    def test_excluded_listings_dropped(self):
        listings = make_listings(3)
        selections = self._selections(
            listings,
            [
                (SelectionDecision.MUST_INCLUDE, 0.9),
                (SelectionDecision.EXCLUDE, 0.1),
                (SelectionDecision.LIKELY_INCLUDE, 0.6),
            ],
        )
        chosen = apply_selection(listings, selections, make_claude_settings("claude"))
        assert [listing.listing_id for listing in chosen] == ["L1", "L3"]

    def test_ordering_by_decision_then_importance(self):
        listings = make_listings(3)
        selections = self._selections(
            listings,
            [
                (SelectionDecision.OPTIONAL, 0.9),
                (SelectionDecision.MUST_INCLUDE, 0.5),
                (SelectionDecision.LIKELY_INCLUDE, 0.8),
            ],
        )
        chosen = apply_selection(listings, selections, make_claude_settings("claude"))
        assert [listing.listing_id for listing in chosen] == ["L2", "L3", "L1"]

    def test_cap_enforced(self):
        listings = make_listings(30)
        selections = self._selections(listings, [(SelectionDecision.LIKELY_INCLUDE, 0.5)] * 30)
        settings = make_claude_settings("claude", factiva_max_selected_articles_per_publication=20)
        assert len(apply_selection(listings, selections, settings)) == 20

    def test_front_page_must_include_survives_cap(self):
        listings = make_listings(6, front_page_count=6)
        # Cap of 2, but three front-page must-includes exist.
        selections = self._selections(
            listings,
            [(SelectionDecision.MUST_INCLUDE, 0.9)] * 3
            + [(SelectionDecision.MUST_INCLUDE, 0.8)] * 3,
        )
        settings = make_claude_settings("claude", factiva_max_selected_articles_per_publication=2)
        chosen = apply_selection(listings, selections, settings)
        assert len(chosen) == 6  # no front-page must-include dropped

    def test_no_quota_padding_when_few_important_stories(self):
        listings = make_listings(10)
        selections = self._selections(
            listings,
            [(SelectionDecision.MUST_INCLUDE, 0.9)] + [(SelectionDecision.EXCLUDE, 0.1)] * 9,
        )
        settings = make_claude_settings(
            "claude",
            factiva_max_selected_articles_per_publication=20,
            factiva_min_selected_articles_per_publication=12,
        )
        assert len(apply_selection(listings, selections, settings)) == 1

    def test_listings_without_a_decision_are_skipped(self):
        listings = make_listings(2)
        chosen = apply_selection(listings, {}, make_claude_settings("claude"))
        assert chosen == []

    def test_needs_full_text_false_skipped_unless_must_include(self):
        listings = make_listings(2)
        selections = {
            "L1": ListingSelection(
                listing_id="L1",
                decision=SelectionDecision.LIKELY_INCLUDE,
                needs_full_text=False,
            ),
            "L2": ListingSelection(
                listing_id="L2",
                decision=SelectionDecision.MUST_INCLUDE,
                needs_full_text=False,
            ),
        }
        chosen = apply_selection(listings, selections, make_claude_settings("claude"))
        assert [listing.listing_id for listing in chosen] == ["L2"]
