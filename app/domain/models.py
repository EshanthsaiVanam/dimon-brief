"""Typed domain models shared across the pipeline (Pydantic v2)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.domain.enums import ArticleType, AuthStatus, ErrorCategory, ExtractionStatus


class ArticleCandidate(BaseModel):
    """A discovered article before retrieval/extraction."""

    model_config = ConfigDict(frozen=True)

    source_name: str
    headline: str
    url: str
    section: str = ""
    byline: str = ""
    published_at: datetime | None = None
    prominence_score: float = 0.0
    article_type: ArticleType = ArticleType.REPORTING
    discovery_method: str = "unknown"
    # The feed's own short description (plain text, bounded). Only the RSS
    # collector uses it as article text; full-text collectors ignore it.
    abstract: str = ""


class RetrievedArticle(BaseModel):
    """A retrieved + extracted article. ``body_text`` is temporary data."""

    source_name: str
    headline: str
    url: str
    canonical_url: str = ""
    section: str = ""
    byline: str = ""
    published_at: datetime | None = None
    updated_at: datetime | None = None
    article_type: ArticleType = ArticleType.REPORTING
    prominence_score: float = 0.0
    discovery_method: str = "unknown"
    body_text: str = ""
    subheadline: str = ""
    word_count: int = 0
    content_hash: str = ""
    extraction_status: ExtractionStatus = ExtractionStatus.PENDING
    extraction_notes: str = ""


class SourceResult(BaseModel):
    """Outcome of collecting one source during a run."""

    source_name: str
    auth_status: AuthStatus = AuthStatus.UNKNOWN
    ok: bool = False
    articles: list[RetrievedArticle] = Field(default_factory=list)
    error_category: ErrorCategory | None = None
    safe_error_message: str = ""
    discovery_method: str = ""


class KeyFact(BaseModel):
    fact: str
    source_support: str = ""
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)


class ArticleSummaryModel(BaseModel):
    """Structured LLM output for a single article. The LLM must not add
    facts that are not supported by the article text."""

    one_sentence_summary: str
    key_facts: list[KeyFact] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)
    # The date the newsworthy EVENT occurred, as the article states it —
    # NOT the publication date (review #7: a January conviction published
    # Monday ran as Monday's news). Free text, display-only, never parsed.
    event_date: str | None = None
    why_it_matters: str = ""
    market_implications: str = ""
    policy_implications: str = ""
    international_implications: str = ""
    article_type: ArticleType = ArticleType.REPORTING
    tone: str = ""
    uncertainties: list[str] = Field(default_factory=list)
    claims_requiring_attribution: list[str] = Field(default_factory=list)
    market_relevance: float = Field(default=0.0, ge=0.0, le=1.0)
    political_relevance: float = Field(default=0.0, ge=0.0, le=1.0)
    international_relevance: float = Field(default=0.0, ge=0.0, le=1.0)


class ClusterSynthesisModel(BaseModel):
    """Structured LLM output for a cross-source cluster synthesis."""

    neutral_headline: str
    what_happened: str
    why_it_matters: str
    whats_new: str = ""
    publications_covering: list[str] = Field(default_factory=list)
    factual_agreement: str = ""
    emphasis_differences: str = ""
    framing_differences: str = ""
    unique_facts: list[str] = Field(default_factory=list)
    reporting_vs_opinion: str = ""
    uncertainties: str = ""


class NarrativeBriefModel(BaseModel):
    """Structured LLM output for the single-article brief.

    ``article_markdown`` is the whole piece; ``takeaways`` are rendered as a
    closing section by the composer (never left to the model's formatting)."""

    title: str
    article_markdown: str
    takeaways: list[str] = Field(default_factory=list)


class EditorialReviewModel(BaseModel):
    """Structured findings from the final editorial review. The reviewer
    reports issues — it never returns a replacement brief."""

    publishable: bool = True
    unsupported_claims: list[str] = Field(default_factory=list)
    citation_issues: list[str] = Field(default_factory=list)
    opinion_labeling_issues: list[str] = Field(default_factory=list)
    publication_attribution_issues: list[str] = Field(default_factory=list)
    repetition_issues: list[str] = Field(default_factory=list)
    uncertainty_issues: list[str] = Field(default_factory=list)
    required_corrections: list[str] = Field(default_factory=list)
    # RECORD_IDs the reviewer actually checked the brief against. The
    # pipeline compares this against the full record set: any covered
    # cluster the review did not confirm makes the brief a draft. (Review
    # #5: truncated records left six clusters unreviewed in a PUBLISHED
    # brief, and the number-role check silently never ran on them.)
    clusters_checked: list[str] = Field(default_factory=list)


class EditorialCorrectionModel(BaseModel):
    """Result of the single narrowly scoped correction pass."""

    corrected_markdown: str


class RankingSignals(BaseModel):
    """Transparent component scores for one cluster, each in [0, 1].

    ``opinion_penalty`` is a 0/1 flag and ``off_topic_penalty`` a keyword
    score; both combine with negative weights."""

    cross_source_coverage: float = 0.0
    homepage_prominence: float = 0.0
    recency: float = 0.0
    new_development: float = 0.0
    economic_significance: float = 0.0
    corporate_significance: float = 0.0
    policy_significance: float = 0.0
    international_significance: float = 0.0
    systemic_risk: float = 0.0
    banking_relevance: float = 0.0
    technology_relevance: float = 0.0
    original_reporting: float = 0.0
    continuing_story_update: float = 0.0
    opinion_penalty: float = 0.0
    off_topic_penalty: float = 0.0
    # Best section placement in the cluster: front page 1.0, business/
    # markets/economy 0.7, anything else 0.2.
    section_priority: float = 0.0
