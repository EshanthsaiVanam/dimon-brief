from datetime import UTC, datetime, timedelta

from app.clustering.cluster import ClusterDraft
from app.domain.enums import ArticleType, ExtractionStatus
from app.domain.models import RankingSignals, RetrievedArticle
from app.ranking import compute_signals, importance_score, rank_clusters

NOW = datetime(2026, 7, 27, 12, 0, tzinfo=UTC)


def make_cluster(
    sources: list[str],
    body: str,
    article_type: ArticleType = ArticleType.REPORTING,
    prominence: float = 0.5,
    published: datetime | None = None,
) -> ClusterDraft:
    draft = ClusterDraft()
    for i, source in enumerate(sources):
        draft.articles.append(
            RetrievedArticle(
                source_name=source,
                headline=f"Headline {i}",
                url=f"https://{source}.example/{i}",
                body_text=body,
                article_type=article_type,
                prominence_score=prominence,
                published_at=published or NOW - timedelta(hours=2),
                extraction_status=ExtractionStatus.EXTRACTED,
            )
        )
    return draft


class TestSignals:
    def test_cross_source_coverage_scales(self):
        one = compute_signals(make_cluster(["wsj"], "plain body"), now=NOW)
        five = compute_signals(
            make_cluster(
                ["wsj", "ny_times", "ny_post", "washington_post", "financial_times"], "plain body"
            ),
            now=NOW,
        )
        assert one.cross_source_coverage == 0.0
        assert five.cross_source_coverage == 1.0

    def test_topic_keywords_drive_relevance(self):
        fed = compute_signals(
            make_cluster(["wsj"], "The Federal Reserve held rates steady as inflation cooled."),
            now=NOW,
        )
        assert fed.economic_significance > 0.0
        transit = compute_signals(
            make_cluster(["wsj"], "The city transit board raised fares."), now=NOW
        )
        assert transit.economic_significance == 0.0

    def test_all_opinion_cluster_penalized(self):
        opinion = compute_signals(
            make_cluster(["wsj"], "body", article_type=ArticleType.OPINION), now=NOW
        )
        assert opinion.opinion_penalty == 1.0
        assert opinion.original_reporting == 0.0

    def test_recency_decays(self):
        fresh = compute_signals(
            make_cluster(["wsj"], "b", published=NOW - timedelta(hours=1)), now=NOW
        )
        old = compute_signals(
            make_cluster(["wsj"], "b", published=NOW - timedelta(hours=30)), now=NOW
        )
        assert fresh.recency > old.recency

    def test_sensational_wording_carries_no_weight(self):
        calm = compute_signals(make_cluster(["wsj"], "The committee reviewed the budget."), now=NOW)
        shouty = compute_signals(
            make_cluster(
                ["wsj"], "SHOCKING! Unbelievable EXPLOSIVE bombshell rocks the committee budget!!!"
            ),
            now=NOW,
        )
        for field in (
            "economic_significance",
            "corporate_significance",
            "policy_significance",
            "international_significance",
            "systemic_risk",
        ):
            assert getattr(shouty, field) <= getattr(calm, field) + 1e-9


class TestScoring:
    def test_weights_configurable(self):
        signals = RankingSignals(economic_significance=1.0)
        default = importance_score(signals)
        boosted = importance_score(signals, {"economic_significance": 10.0})
        assert boosted > default

    def test_unknown_weight_keys_ignored(self):
        signals = RankingSignals()
        assert importance_score(signals, {"nonsense_key": 99.0}) == importance_score(signals)

    def test_opinion_penalty_reduces_score(self):
        base = RankingSignals(recency=1.0)
        with_penalty = RankingSignals(recency=1.0, opinion_penalty=1.0)
        assert importance_score(with_penalty) < importance_score(base)

    def test_rank_clusters_orders_by_importance(self):
        big = make_cluster(
            ["wsj", "ny_times", "financial_times"],
            "The Federal Reserve held interest rates steady amid inflation and recession concerns.",
            prominence=0.9,
        )
        small = make_cluster(
            ["ny_post"], "A local bakery celebrated its anniversary.", prominence=0.1
        )
        ranked = rank_clusters([small, big], now=NOW)
        assert ranked[0][0] is big
        assert ranked[0][2] > ranked[1][2]

    def test_component_scores_inspectable(self):
        cluster = make_cluster(["wsj"], "Congress passed a regulation bill.")
        ranked = rank_clusters([cluster], now=NOW)
        _, signals, score = ranked[0]
        assert isinstance(signals, RankingSignals)
        assert score == importance_score(signals)
