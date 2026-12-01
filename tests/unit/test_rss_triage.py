"""RSS candidate triage: NY Post gets the same Claude selection stage as the
Factiva papers (review #5: its uncurated feed carried a sports obituary while
its chip coverage never reached the corpus)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

import pytest

from app.domain.enums import ArticleType
from app.domain.models import ArticleCandidate
from app.llm.base import LLMProvider, TokenUsage
from app.summarization.selection import select_rss_candidates
from tests.conftest import make_claude_settings

NOW = datetime(2026, 7, 28, 8, 0, tzinfo=UTC)


def make_candidate(
    i: int, headline: str, section: str = "us-news", prominence: float = 0.9
) -> ArticleCandidate:
    return ArticleCandidate(
        source_name="ny_post",
        headline=headline,
        url=f"https://nypost.example/{section}/{i}",
        section=section,
        published_at=NOW,
        prominence_score=prominence,
        article_type=ArticleType.REPORTING,
        discovery_method="rss",
    )


class KeywordSelector(LLMProvider):
    """Excludes listings whose headline carries obituary/sports wording;
    everything else is must_include."""

    name = "keyword-selector"
    model = "stub"

    def __init__(self, fail: bool = False) -> None:
        super().__init__()
        self.fail = fail
        self.calls = 0

    async def _complete_text(
        self, system, prompt, max_tokens, schema_json=None, model=None
    ) -> tuple[str, TokenUsage]:
        if self.fail:
            raise RuntimeError("provider down")
        self.calls += 1
        rows = re.findall(r"LISTING_ID: (\w+) \| SECTION: [^|]+\| HEADLINE: ([^|\n]+)", prompt)
        selections = []
        for listing_id, headline in rows:
            off_topic = any(t in headline.lower() for t in ("obituary", "cause of death", "rams"))
            selections.append(
                {
                    "listing_id": listing_id,
                    "decision": "exclude" if off_topic else "must_include",
                    "importance": 0.2 if off_topic else 0.9,
                    "category": "other" if off_topic else "markets",
                    "reason": "scripted",
                    "needs_full_text": not off_topic,
                }
            )
        return json.dumps({"selections": selections}), TokenUsage(10, 5)


class TestSelectRssCandidates:
    async def test_excludes_off_topic_and_caps(self):
        settings = make_claude_settings("x")
        candidates = [
            make_candidate(0, "Chip rout deepens as memory prices collapse", "business"),
            make_candidate(1, "Rams legend's cause of death revealed", "top"),
            make_candidate(2, "Congress demands CXMT national-security probe", "us-news"),
            make_candidate(3, "Explosives plot conviction after clerk tip", "us-news"),
            make_candidate(4, "Mayor announces subway budget deal", "us-news"),
        ]
        chosen = await select_rss_candidates(
            candidates, "New York Post", KeywordSelector(), None, settings, cap=3
        )
        assert len(chosen) == 3
        headlines = [c.headline for c in chosen]
        assert not any("Rams" in h for h in headlines)
        assert any("Chip rout" in h for h in headlines)

    async def test_unavailable_provider_raises_for_caller_fallback(self):
        settings = make_claude_settings("x")
        with pytest.raises(RuntimeError):
            await select_rss_candidates(
                [make_candidate(0, "A story")],
                "New York Post",
                KeywordSelector(fail=True),
                None,
                settings,
                cap=3,
            )

    async def test_backfill_never_reaches_for_excluded_items(self):
        # Only one includable story: the floor tops up from includable
        # decisions only — excluded sports/obituary items stay out even if
        # the result is short.
        settings = make_claude_settings("x")
        candidates = [
            make_candidate(0, "Chip rout deepens", "business"),
            make_candidate(1, "Rams legend's cause of death revealed", "top"),
            make_candidate(2, "Rams obituary follow-up", "top"),
        ]
        chosen = await select_rss_candidates(
            candidates, "New York Post", KeywordSelector(), None, settings, cap=3
        )
        assert [c.headline for c in chosen] == ["Chip rout deepens"]
