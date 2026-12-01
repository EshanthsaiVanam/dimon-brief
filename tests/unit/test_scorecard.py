"""The per-brief quality scorecard and its agreed thresholds (2026-10-01)."""

from __future__ import annotations

from app.quality.scorecard import (
    QualityThresholds,
    compute_scorecard,
    load_history,
    load_scorecard,
    render_section,
    save_scorecard,
    writer_citations,
)

URLS = {
    "https://w.test/1": "wsj",
    "https://w.test/2": "wsj",
    "https://n.test/1": "ny_times",
    "https://n.test/2": "ny_times",
    "https://p.test/1": "ny_post",
}
BRIEF = (
    "# DIMON BRIEF\n\nText [WSJ](https://w.test/1) and [WSJ](https://w.test/2). "
    "The [Times](https://n.test/1), the [Times](https://n.test/2), [Post](https://p.test/1).\n\n"
    "## ALSO ON THE FRONT AND BUSINESS PAGES\n\n- [Post](https://p.test/1) [Post](https://p.test/1)\n\n"
    "## SOURCE HEALTH\n\n- ok\n"
)


def _card(**overrides):
    args = {
        "briefing_date": "2026-10-01",
        "status": "PUBLISHED",
        "markdown": BRIEF,
        "words": 3500,
        "stories_covered": 10,
        "sources": ["wsj", "ny_times"],
        "url_sources": URLS,
        "review_rounds": 1,
        "grounding_flags": 0,
        "duration_seconds": 2400.0,
    }
    args.update(overrides)
    return compute_scorecard(**args)


class TestCitations:
    def test_only_the_written_brief_counts(self):
        # The roundup's two Post links are code-written, not citations.
        assert writer_citations(BRIEF, URLS) == {"wsj": 2, "ny_times": 2, "ny_post": 1}


class TestThresholds:
    def test_a_good_day_is_in_range(self):
        card = _card()
        assert card.breaches == []
        assert card.published

    def test_each_threshold_is_enforced(self):
        card = _card(
            status="DRAFT_REVIEW_REQUIRED",
            words=4327,
            stories_covered=13,
            sources=["wsj", "ny_times", "ny_post", "washington_post"],
            review_rounds=3,
            grounding_flags=2,
        )
        text = " | ".join(card.breaches)
        assert "not published" in text
        assert "4327 words, above the 3800 maximum" in text
        assert "13 stories, above the 12 maximum" in text
        assert "ny_post cited 1 time(s)" in text
        assert "washington_post cited 0 time(s)" in text
        assert "3 review rounds" in text
        assert "2 ungrounded" in text

    def test_lower_bounds(self):
        text = " | ".join(_card(words=2900, stories_covered=6).breaches)
        assert "below the 3200 minimum" in text and "below the 8 minimum" in text

    def test_thresholds_are_configurable(self):
        card = _card(words=4300, thresholds=QualityThresholds(max_words=4500))
        assert card.breaches == []


class TestStorage:
    def test_round_trip_and_history_keeps_the_latest_per_day(self, tmp_path):
        save_scorecard(tmp_path, _card(words=4000))
        save_scorecard(tmp_path, _card(words=3500))
        save_scorecard(tmp_path, _card(briefing_date="2026-10-02", words=3300))
        assert load_scorecard(tmp_path, "2026-10-01").words == 3500
        history = load_history(tmp_path)
        assert [h["briefing_date"] for h in history] == ["2026-10-02", "2026-10-01"]
        assert history[1]["words"] == 3500

    def test_missing_files_are_not_errors(self, tmp_path):
        assert load_scorecard(tmp_path, "2026-10-01") is None
        assert load_history(tmp_path) == []

    def test_report_section_names_breaches(self):
        lines = render_section(_card(words=4327))
        assert "## Quality scorecard" in lines
        assert any("OUT OF RANGE: 4327 words" in line for line in lines)
        assert any("All within range" in line for line in render_section(_card()))


class TestDashboard:
    def test_quality_page_and_api_render_history(self, app_settings):
        from fastapi.testclient import TestClient

        from app.api.server import create_app

        save_scorecard(app_settings.resolve(app_settings.reports_dir), _card(words=4327))
        with TestClient(create_app()) as client:
            page = client.get("/quality")
            api = client.get("/api/quality/history").json()
        assert page.status_code == 200
        assert "4327" in page.text and "above the 3800 maximum" in page.text
        assert api["ok"] is True and api["history"][0]["words"] == 4327
