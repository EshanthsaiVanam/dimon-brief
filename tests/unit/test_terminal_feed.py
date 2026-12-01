"""The brief as a terminal feed (GET /api/brief/latest).

The startup project's terminal reads JSON panels with a fixed contract:
``{"ok": true, ..., "provenance": {...}}`` or ``{"ok": false, "error": ...}``,
news items as ``NewsItem`` and per-source health as ``SourceOutcome`` (all
times epoch seconds, links http/https only). This pins that shape so the
brief can be added there as a panel without either side guessing.
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.api.terminal_feed import ArticleRef, SourceRef, build_brief_payload, refused

GENERATED = datetime(2026, 10, 1, 13, 0, tzinfo=UTC)
NOW = GENERATED.timestamp() + 600

MARKDOWN = (
    "# The Dimon Brief\n\n"
    "Stocks held up as yields rose ([WSJ](https://example.test/wsj/stocks)). "
    "The UAW gained ground ([NYT](https://example.test/nyt/uaw)), "
    "and again ([NYT](https://example.test/nyt/uaw)). "
    "A pseudo link ([x](javascript:alert(1))) and a relative one ([y](/local)).\n"
)

ARTICLES = [
    ArticleRef(
        url="https://example.test/wsj/stocks",
        headline="Stocks Stand Up To Rising Bond Yields",
        published_at=datetime(2026, 10, 1, 4, 0, tzinfo=UTC),
        source_key="wsj",
        source_name="Wall Street Journal",
    ),
    ArticleRef(
        url="https://example.test/nyt/uaw",
        headline="U.A.W.'s Rise Jolts Politics In New York",
        published_at=None,
        source_key="ny_times",
        source_name="New York Times",
    ),
]

SOURCES = [
    SourceRef("wsj", "Wall Street Journal", GENERATED, ""),
    SourceRef("ny_times", "New York Times", GENERATED, ""),
    SourceRef("financial_times", "Financial Times", None, "Factiva requires reauthentication"),
]


def _payload() -> dict:
    return build_brief_payload(
        briefing_date="2026-10-01",
        title="The Dimon Brief",
        status="PUBLISHED",
        word_count=3458,
        read_minutes=16,
        generated_at=GENERATED,
        markdown=MARKDOWN,
        articles=ARTICLES,
        sources=SOURCES,
        now=NOW,
    )


class TestPayloadShape:
    def test_envelope_and_provenance(self):
        payload = _payload()
        assert payload["ok"] is True
        assert payload["brief_date"] == "2026-10-01"
        prov = payload["provenance"]
        assert prov["source"] == "Dimon Brief"
        assert prov["freshness"] == "daily"
        assert prov["fetched_at"] == GENERATED.timestamp()
        assert prov["age_seconds"] == 600
        assert prov["latency_ms"] is None
        assert prov["served_at"] == NOW

    def test_items_are_the_cited_articles_once_each_http_only(self):
        items = _payload()["items"]
        assert [item["link"] for item in items] == [
            "https://example.test/wsj/stocks",
            "https://example.test/nyt/uaw",
        ]
        first = items[0]
        assert set(first) == {"title", "link", "published", "source_key", "source", "region"}
        assert first["title"] == "Stocks Stand Up To Rising Bond Yields"
        assert first["published"] == datetime(2026, 10, 1, 4, 0, tzinfo=UTC).timestamp()
        assert items[1]["published"] is None

    def test_source_outcomes_name_the_failed_paper(self):
        outcomes = {o["key"]: o for o in _payload()["sources"]}
        assert outcomes["wsj"]["state"] == "ok"
        assert outcomes["wsj"]["count"] == 1
        assert outcomes["ny_times"]["count"] == 1
        ft = outcomes["financial_times"]
        assert ft["state"] == "failed"
        assert ft["reason"] == "Factiva requires reauthentication"
        assert ft["count"] == 0
        assert ft["fetched_at"] is None and ft["age_seconds"] is None
        assert set(ft) == {
            "key",
            "name",
            "region",
            "state",
            "reason",
            "fetched_at",
            "age_seconds",
            "latency_ms",
            "count",
        }

    def test_ft_is_filed_under_uk(self):
        outcomes = {o["key"]: o for o in _payload()["sources"]}
        assert outcomes["financial_times"]["region"] == "UK"
        assert outcomes["wsj"]["region"] == "US"

    def test_refusal_carries_no_content(self):
        assert refused("no brief has been generated yet") == {
            "ok": False,
            "error": "no brief has been generated yet",
        }


class TestEndpoint:
    def test_no_brief_is_a_200_refusal(self, app_settings):
        from fastapi.testclient import TestClient

        from app.api.server import create_app

        with TestClient(create_app()) as client:
            response = client.get("/api/brief/latest")
        assert response.status_code == 200
        assert response.json() == {"ok": False, "error": "no brief has been generated yet"}

    def test_latest_brief_is_served(self, app_settings, tmp_path):
        from fastapi.testclient import TestClient

        from app.api.server import create_app
        from app.database import models as db
        from app.database.engine import session_scope

        md_path = tmp_path / "brief.md"
        md_path.write_text(MARKDOWN, encoding="utf-8")
        with session_scope() as session:
            session.add(
                db.Briefing(
                    briefing_date="2026-10-01",
                    title="The Dimon Brief",
                    markdown_path=str(md_path),
                    word_count=3458,
                    estimated_read_minutes=16,
                    generated_at=GENERATED,
                    status="PUBLISHED",
                )
            )

        with TestClient(create_app()) as client:
            payload = client.get("/api/brief/latest").json()
        assert payload["ok"] is True
        assert payload["brief_date"] == "2026-10-01"
        assert payload["status"] == "PUBLISHED"
        assert [item["link"] for item in payload["items"]] == [
            "https://example.test/wsj/stocks",
            "https://example.test/nyt/uaw",
        ]
        assert "provenance" in payload
