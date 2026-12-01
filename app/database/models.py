"""SQLAlchemy 2 ORM models.

Permanent records hold metadata, hashes, summaries, and briefs. Full article
text lives only in ``TemporaryArticleContent`` and is purged on schedule.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class Source(Base):
    __tablename__ = "sources"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    display_name: Mapped[str] = mapped_column(String(128), default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    auth_status: Mapped[str] = mapped_column(String(32), default="UNKNOWN")
    verification_label: Mapped[str] = mapped_column(
        String(48), default="UNVERIFIED_PENDING_USER_AUTH"
    )
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_failure_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str] = mapped_column(String(48), default="")
    last_error_safe_message: Mapped[str] = mapped_column(String(400), default="")

    articles: Mapped[list[Article]] = relationship(back_populates="source")


class CollectionRun(Base):
    __tablename__ = "collection_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_date: Mapped[str] = mapped_column(String(10), index=True)  # YYYY-MM-DD local
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(32), default="running")
    article_count: Mapped[int] = mapped_column(Integer, default=0)
    cluster_count: Mapped[int] = mapped_column(Integer, default=0)
    briefing_id: Mapped[int | None] = mapped_column(ForeignKey("briefings.id"))
    error_summary: Mapped[str] = mapped_column(Text, default="")
    # Last completed pipeline stage (PipelineCheckpoint value) for resume and
    # dashboard visibility.
    checkpoint: Mapped[str] = mapped_column(String(64), default="", server_default="")
    # Safe LLM metrics only (call counts, cache hits, token totals, categories)
    # — never prompts, article text, or credentials.
    llm_metrics_json: Mapped[str] = mapped_column(Text, default="{}", server_default="{}")

    events: Mapped[list[RunEvent]] = relationship(back_populates="run")


class Article(Base):
    __tablename__ = "articles"
    __table_args__ = (UniqueConstraint("source_id", "content_hash", name="uq_article_source_hash"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("sources.id"), index=True)
    headline: Mapped[str] = mapped_column(String(512))
    byline: Mapped[str] = mapped_column(String(256), default="")
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    section: Mapped[str] = mapped_column(String(128), default="")
    article_type: Mapped[str] = mapped_column(String(32), default="reporting")
    url: Mapped[str] = mapped_column(String(1024), default="")
    canonical_url: Mapped[str] = mapped_column(String(1024), index=True)
    content_hash: Mapped[str] = mapped_column(String(64), index=True)
    prominence_score: Mapped[float] = mapped_column(Float, default=0.0)
    word_count: Mapped[int] = mapped_column(Integer, default=0)
    extraction_status: Mapped[str] = mapped_column(String(32), default="pending")
    discovery_method: Mapped[str] = mapped_column(String(64), default="unknown")
    discovered_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    retrieved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    source: Mapped[Source] = relationship(back_populates="articles")
    summary: Mapped[ArticleSummary | None] = relationship(back_populates="article", uselist=False)
    temp_content: Mapped[TemporaryArticleContent | None] = relationship(
        back_populates="article", uselist=False, cascade="all, delete-orphan"
    )


class TemporaryArticleContent(Base):
    """Full extracted article text — temporary by design, purged on schedule."""

    __tablename__ = "temporary_article_content"

    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"), primary_key=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)

    article: Mapped[Article] = relationship(back_populates="temp_content")


class ArticleSummary(Base):
    __tablename__ = "article_summaries"

    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"), primary_key=True)
    summary: Mapped[str] = mapped_column(Text, default="")
    key_facts_json: Mapped[str] = mapped_column(Text, default="[]")
    entities_json: Mapped[str] = mapped_column(Text, default="[]")
    market_relevance: Mapped[float] = mapped_column(Float, default=0.0)
    political_relevance: Mapped[float] = mapped_column(Float, default=0.0)
    international_relevance: Mapped[float] = mapped_column(Float, default=0.0)
    uncertainty_notes: Mapped[str] = mapped_column(Text, default="")
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    model: Mapped[str] = mapped_column(String(128), default="")
    prompt_version: Mapped[str] = mapped_column(String(32), default="")

    article: Mapped[Article] = relationship(back_populates="summary")


class StoryCluster(Base):
    __tablename__ = "story_clusters"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("collection_runs.id"), index=True)
    canonical_title: Mapped[str] = mapped_column(String(512))
    event_summary: Mapped[str] = mapped_column(Text, default="")
    importance_score: Mapped[float] = mapped_column(Float, default=0.0)
    novelty_score: Mapped[float] = mapped_column(Float, default=0.0)
    signals_json: Mapped[str] = mapped_column(Text, default="{}")
    synthesis_json: Mapped[str] = mapped_column(Text, default="{}")
    category: Mapped[str] = mapped_column(String(64), default="")
    first_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    most_recent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    memberships: Mapped[list[ClusterMembership]] = relationship(
        back_populates="cluster", cascade="all, delete-orphan"
    )


class ClusterMembership(Base):
    __tablename__ = "cluster_memberships"

    cluster_id: Mapped[int] = mapped_column(ForeignKey("story_clusters.id"), primary_key=True)
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id"), primary_key=True)
    similarity_score: Mapped[float] = mapped_column(Float, default=0.0)
    framing_label: Mapped[str] = mapped_column(String(128), default="")
    relation: Mapped[str] = mapped_column(String(32), default="same_event")

    cluster: Mapped[StoryCluster] = relationship(back_populates="memberships")
    article: Mapped[Article] = relationship()


class Briefing(Base):
    __tablename__ = "briefings"

    id: Mapped[int] = mapped_column(primary_key=True)
    briefing_date: Mapped[str] = mapped_column(String(10), index=True)
    title: Mapped[str] = mapped_column(String(256), default="")
    executive_summary: Mapped[str] = mapped_column(Text, default="")
    markdown_path: Mapped[str] = mapped_column(String(512), default="")
    html_path: Mapped[str] = mapped_column(String(512), default="")
    word_count: Mapped[int] = mapped_column(Integer, default=0)
    estimated_read_minutes: Mapped[int] = mapped_column(Integer, default=0)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    model: Mapped[str] = mapped_column(String(128), default="")
    status: Mapped[str] = mapped_column(String(32), default="PUBLISHED")
    validation_notes: Mapped[str] = mapped_column(Text, default="")


class RunEvent(Base):
    __tablename__ = "run_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("collection_runs.id"), index=True)
    severity: Mapped[str] = mapped_column(String(16), default="info")
    component: Mapped[str] = mapped_column(String(64), default="")
    safe_message: Mapped[str] = mapped_column(String(500), default="")
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    run: Mapped[CollectionRun] = relationship(back_populates="events")


class LLMCacheEntry(Base):
    """Response cache keyed by (content hash, task type, model, prompt version)."""

    __tablename__ = "llm_cache"

    cache_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    response_json: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(128), default="")
    task_type: Mapped[str] = mapped_column(String(64), default="")
    prompt_version: Mapped[str] = mapped_column(String(32), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
