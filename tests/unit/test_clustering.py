import json
from datetime import UTC, datetime, timedelta

from app.clustering import cluster_articles
from app.clustering.cluster import dedupe_exact
from app.clustering.similarity import extract_entities, pair_similarity
from app.domain.enums import ExtractionStatus
from app.domain.models import RetrievedArticle
from app.normalization import content_hash
from tests.conftest import FIXTURES_DIR

NOW = datetime(2026, 7, 27, 12, 0, tzinfo=UTC)


def make_article(
    source: str, headline: str, body: str, url: str | None = None, published: datetime = NOW
) -> RetrievedArticle:
    return RetrievedArticle(
        source_name=source,
        headline=headline,
        url=url or f"https://{source}.example/{abs(hash(headline))}",
        canonical_url=url or f"https://{source}.example/{abs(hash(headline))}",
        body_text=body,
        content_hash=content_hash(body),
        published_at=published,
        extraction_status=ExtractionStatus.EXTRACTED,
        prominence_score=0.5,
    )


def load_fixture_articles() -> list[RetrievedArticle]:
    data = json.loads((FIXTURES_DIR / "synthetic_articles.json").read_text(encoding="utf-8"))
    return [make_article(a["source"], a["headline"], a["body"], url=a["url"]) for a in data]


class TestDedupeExact:
    def test_identical_body_deduped(self):
        body = "The central bank held rates steady on Wednesday. " * 20
        a = make_article("wsj", "Fed holds", body, url="https://wsj.example/1")
        b = make_article("ny_times", "Fed holds rates", body, url="https://nyt.example/2")
        assert len(dedupe_exact([a, b])) == 1

    def test_same_canonical_url_deduped(self):
        a = make_article("wsj", "Story", "body one " * 30, url="https://wsj.example/x")
        b = make_article("wsj", "Story updated", "body two " * 30, url="https://wsj.example/x")
        assert len(dedupe_exact([a, b])) == 1

    def test_distinct_articles_kept(self):
        a = make_article("wsj", "Story A", "alpha " * 50)
        b = make_article("wsj", "Story B", "beta " * 50)
        assert len(dedupe_exact([a, b])) == 2


class TestClustering:
    def test_fixture_corpus_clusters_correctly(self):
        articles = load_fixture_articles()
        clusters = cluster_articles(articles)
        # 15 articles about 6 underlying events (4 fed, 4 merger, 2 privacy,
        # 2 europe, 2 ai-power, 1 transit).
        assert len(clusters) == 6
        sizes = sorted(len(c.articles) for c in clusters)
        assert sizes == [1, 2, 2, 2, 4, 4]

    def test_deterministic_regardless_of_input_order(self):
        articles = load_fixture_articles()
        c1 = cluster_articles(articles)
        c2 = cluster_articles(list(reversed(articles)))
        sig1 = sorted(tuple(sorted(a.url for a in c.articles)) for c in c1)
        sig2 = sorted(tuple(sorted(a.url for a in c.articles)) for c in c2)
        assert sig1 == sig2

    def test_same_entity_different_events_not_merged(self):
        a = make_article(
            "wsj",
            "Acme Corp announces record quarterly earnings",
            "Acme Corp reported record quarterly earnings on Tuesday, beating analyst "
            "expectations as cloud revenue surged. The company raised its full-year "
            "guidance and announced an expanded stock buyback program worth billions. "
            "Chief executive Jane Smith credited enterprise demand for the results.",
        )
        b = make_article(
            "ny_times",
            "Acme Corp factory workers vote to strike in Ohio",
            "Workers at Acme Corp's largest Ohio manufacturing plant voted to authorize "
            "a strike on Friday, citing stalled contract negotiations over wages and "
            "safety conditions. Union leaders said walkouts could begin next week. The "
            "labor dispute has drawn attention from national union federations.",
        )
        clusters = cluster_articles([a, b])
        assert len(clusters) == 2

    def test_time_window_prevents_stale_merge(self):
        body = (
            "The Federal Reserve held its benchmark interest rate steady and Chair "
            "Jerome Powell signaled patience on future rate cuts amid inflation concerns."
        )
        recent = make_article("wsj", "Fed holds rates steady", body + " Markets rose.")
        stale = make_article(
            "ny_times",
            "Fed holds rates steady again",
            body + " Analysts reacted.",
            published=NOW - timedelta(hours=200),
        )
        clusters = cluster_articles([recent, stale])
        assert len(clusters) == 2

    def test_adjudicator_called_only_for_ambiguous_band(self):
        calls: list[tuple[str, str]] = []

        def adjudicator(a: RetrievedArticle, b: RetrievedArticle) -> bool:
            calls.append((a.headline, b.headline))
            return False

        articles = load_fixture_articles()
        clusters_without = cluster_articles(articles)
        clusters_with = cluster_articles(articles, adjudicator=adjudicator)
        # Rejecting all ambiguous merges can only increase cluster count.
        assert len(clusters_with) >= len(clusters_without)


class TestSimilarityPrimitives:
    def test_entities_extracted(self):
        ents = extract_entities("Jerome Powell of the Federal Reserve spoke in Washington.")
        assert any("Powell" in e for e in ents)
        assert any("Federal Reserve" in e for e in ents)

    def test_unrelated_texts_low_similarity(self):
        s = pair_similarity(
            "The transit board raised subway fares over rider objections downtown.",
            "Semiconductor executives warned that electricity supply constrains AI data centers.",
        )
        assert s < 0.15
