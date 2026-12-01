"""Application configuration.

Loads .env at runtime via pydantic-settings. Secret values are held in
``SecretStr`` fields and are never logged or rendered by the dashboard.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent

DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5"
DEFAULT_OPENAI_MODEL = "gpt-4o"

# Ranking weights are configuration, not code. Keys must match RankingSignals fields.
DEFAULT_RANKING_WEIGHTS: dict[str, float] = {
    "cross_source_coverage": 3.0,
    "homepage_prominence": 1.5,
    "recency": 1.0,
    "new_development": 2.0,
    "economic_significance": 2.0,
    "corporate_significance": 1.5,
    "policy_significance": 1.5,
    "international_significance": 1.5,
    "systemic_risk": 2.0,
    "banking_relevance": 1.5,
    "technology_relevance": 1.0,
    "original_reporting": 1.0,
    "continuing_story_update": 0.5,
    # -1.0 out of a ~20-point weight sum never displaced an opinion column
    # from the top-N (review #7); -2.0 is a real demotion, still not a ban —
    # a genuinely important opinion cluster can outweigh it.
    "opinion_penalty": -2.0,
    # Sports, entertainment, lifestyle, and local crime do not belong in a
    # finance/geopolitics brief unless other signals prove them market-moving
    # (a strong penalty a genuinely significant story can still outweigh).
    "off_topic_penalty": -3.0,
    # Front-page and business/markets placement is the paper's own judgment
    # of importance; the brief should follow it.
    "section_priority": 1.5,
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: Literal["development", "production", "test"] = "development"
    app_host: str = "127.0.0.1"
    # 8765 belongs to the startup project's verified surface (its QA_PORT), and
    # its terminal uses 8781/8792; the dashboard stays clear of all three.
    app_port: int = 8770
    app_timezone: str = "America/Chicago"

    # "offline" (default): no LLM at all — an extractive digest that needs no
    #   account, so a fresh clone produces a brief with zero credentials.
    # "claude_cli": the locally signed-in Claude Code CLI (your Claude
    #   subscription; no API key) — full synthesis, review, and narrative.
    # "anthropic" / "openai": metered API keys (advanced, opt-in).
    # "mock": deterministic test double (tests only).
    llm_provider: Literal["offline", "claude_cli", "anthropic", "openai", "mock"] = "offline"
    llm_timeout_seconds: float = 120.0
    llm_max_concurrency: int = 4

    # --- Claude Code CLI (subscription) settings -------------------------
    claude_binary: str = "claude"
    claude_model: str = ""  # empty = Claude Code's default model
    claude_timeout_seconds: float = 1200.0
    claude_max_retries: int = 2
    claude_max_concurrent_processes: int = 1
    claude_no_session_persistence: bool = True
    claude_articles_per_batch: int = 10
    claude_clusters_per_batch: int = 6
    claude_max_input_words_per_batch: int = 30_000
    claude_enable_final_review: bool = True
    # Review -> correct -> review again, at most this many correction rounds
    # before the brief is left as a draft (~5 minutes of Claude per round).
    claude_review_max_rounds: int = 3
    # Quality scorecard thresholds (agreed 2026-10-01). Breaches show in the
    # run report and are emailed by the morning watchdog.
    quality_min_words: int = 3200
    quality_max_words: int = 3800
    quality_min_stories: int = 8
    quality_max_stories: int = 12
    quality_min_citations_per_source: int = 2
    quality_max_review_rounds: int = 2
    enable_degraded_brief: bool = True

    # Per-task Claude model routing (CLI aliases: "sonnet", "opus", or a full
    # model name; empty = CLAUDE_MODEL / Claude Code's own default).
    claude_selection_model: str = "sonnet"
    claude_article_summary_model: str = "sonnet"
    claude_cluster_synthesis_model: str = "opus"
    claude_brief_composition_model: str = "opus"
    claude_editorial_review_model: str = "sonnet"

    # --- Collector selection ----------------------------------------------
    # "rss" (default): public RSS feeds for all five publications — headline,
    #   link, timestamp, abstract. No credentials; a light/demo brief.
    # "factiva": full text through your own institution's Factiva access
    #   (WSJ/NYT/WaPo/FT) plus NY Post's direct adapter; see INGESTION_MODE.
    collector: Literal["rss", "factiva"] = "rss"

    # --- Ingestion routing (COLLECTOR=factiva only) -----------------------
    # factiva_primary: WSJ/NYT/WaPo/FT via Factiva, NY Post direct.
    # direct_only: legacy per-publisher adapters (advanced).
    ingestion_mode: Literal["factiva_primary", "direct_only"] = "factiva_primary"
    enable_factiva: bool = True
    enable_direct_nypost: bool = True
    enable_direct_wsj: bool = False
    enable_direct_nyt: bool = False
    enable_direct_wapo: bool = False
    enable_direct_ft: bool = False

    # --- Factiva collection ----------------------------------------------
    # Entry point for EVERY session: the UT Libraries database page. It
    # redirects by itself through EZproxy (UT SSO + Duo when asked) and lands
    # on the Factiva Search page — no link to click.
    factiva_entry_url: str = "https://guides.lib.utexas.edu/db/144"
    # Factiva Home = the Newsstand (WSJ/NYT/WaPo columns), opened after the
    # entry link has signed in. The old snapshot-factiva…/Pages/Index default
    # was never the route in (user-confirmed 2026-09-28).
    factiva_start_url: str = (
        "https://global-factiva-com.ezproxy.lib.utexas.edu/sb/SimpleSearch.aspx?NAPC=p"
    )
    # Optional explicit Newsstand route. The modern UI renders the home page
    # client-side and the Newsstand may live on its own path; set this once
    # the real route is known (see: run-source factiva --dump-dom).
    factiva_newsstand_url: str = ""
    # Seconds to let the client-rendered app finish painting before parsing.
    # The Newsstand is heavy (hundreds of images); reading it too early finds
    # no publication columns at all.
    factiva_render_wait_seconds: float = 20.0
    # Seconds granted to a SIGN-IN chain after auto-recovery acts, which is a
    # different animal from painting a page: EZproxy → UT IdP → Duo
    # trusted-device → back through the proxy is several redirects, and it is
    # slowest exactly when the machine has just woken for the 07:00 run. Reusing
    # the 20s render budget made recovery a race it could lose for no reason.
    factiva_signin_settle_seconds: float = 90.0
    # Seconds to wait for a column's ROWS to refresh after switching section.
    # The dropdown reads back instantly while the rows lag, so this is the real
    # switch cost. It was a hardcoded 12s, which lost the NYT's 'Foreign Desk'
    # repeatedly and WaPo's 'A Section' on 2026-08-13. Ends the moment the rows
    # move, and logs how long they took, so the budget stays a measurement.
    factiva_section_switch_wait_seconds: float = 45.0
    # Stored-credential SSO submissions allowed per run. NOT one: the chain
    # legitimately presents a sign-in form twice — once when the proxied start
    # URL bounces, and again after re-entering through the UT Libraries link —
    # and a budget of one was spent on the first, leaving the second (the one
    # that actually reaches Factiva) permanently unfillable. Bounded to keep
    # repeated submissions, and therefore lockout, impossible.
    factiva_max_sso_submissions: int = 2
    factiva_publications: str = "wsj,nyt,wapo,ft"
    # "World" resolves per paper (WSJ "Worldwide", NYT "Foreign Desk"); papers
    # without a world section simply skip it. Two sections starved the NYT of
    # geopolitics coverage entirely (AI review, 07-28).
    factiva_sections: str = "Front Page,Business & Finance,World"
    factiva_max_listings_per_section: int = 50
    # Per paper. The first live brief selected 17 WSJ articles and ballooned;
    # this cap keeps the corpus reviewable and the run fast. Raised 8 -> 10
    # (review round 8): front-page stories (WSJ's RFK Jr.) and FT newsletter
    # leads were dying 'over capacity' on heavy days. The extra candidates
    # feed selection quality and the roundup — the brief's own cluster
    # budget and word targets are unchanged, so length does not grow.
    factiva_max_selected_articles_per_publication: int = 10
    factiva_min_selected_articles_per_publication: int = 12
    factiva_listing_batch_size: int = 30
    factiva_require_full_text: bool = True
    factiva_timeout_seconds: float = 90.0
    factiva_page_delay_seconds: float = 2.0
    factiva_max_concurrent_pages: int = 1
    factiva_use_view_all: bool = True
    factiva_max_carousel_pages: int = 3

    # --- Factiva search (Financial Times) ---------------------------------
    # The FT is not a Newsstand column on this account, so it is collected
    # through the Search Builder with a source restriction — the same search
    # a signed-in user would run.
    factiva_search_url: str = (
        "https://global-factiva-com.ezproxy.lib.utexas.edu/sb/default.aspx?NAPC=S"
    )
    factiva_search_date_range: str = "In the last day"
    factiva_search_sort: str = "Most recent first"
    factiva_search_max_results: int = 60
    # How long the results page may take to render its first row. The live
    # search regularly needs minutes; settling early is what lost the FT on
    # 2026-08-07, so this waits well past the general render budget. It costs
    # nothing when rows arrive (the wait ends the moment they do) and bounds
    # the two attempts at six minutes when they never do.
    factiva_search_rows_wait_seconds: float = 180.0
    # Override the FT's Factiva source codes (comma separated) if Factiva
    # renames them. Source codes are public identifiers, not credentials.
    factiva_ft_source_codes: str = ""

    # --- Optional metered API providers (advanced; disabled by default) --
    # There is NO automatic fallback from claude_cli to these, ever.
    enable_api_providers: bool = False
    allow_paid_api_fallback: bool = False
    anthropic_api_key: SecretStr = SecretStr("")
    openai_api_key: SecretStr = SecretStr("")
    anthropic_model: str = ""
    openai_model: str = ""

    database_url: str = "sqlite:///data/dimon_brief.db"
    browser_profile_dir: Path = Path("data/browser-profile")
    # Saved browser session state (cookies). Git-ignored and agent-read-denied.
    auth_dir: Path = Path("data/auth")
    output_dir: Path = Path("data/briefs")
    # Per-run selection/verification paper trail (markdown; git-ignored —
    # it carries real headlines). Lets coverage claims be audited without
    # touching the database.
    reports_dir: Path = Path("data/reports")
    # Watchdog alerts and status lines (git-ignored). A silently skipped
    # morning run is not acceptable — this is the always-written channel.
    alerts_dir: Path = Path("data/alerts")
    temp_dir: Path = Path("data/temp")
    cache_dir: Path = Path("data/cache")
    lock_dir: Path = Path("data/locks")
    temp_article_retention_hours: int = 24

    # 07:00 local (Central) == 08:00 Eastern: the brief generates right
    # before the 8:30 a.m. ET economic-data window and the market open.
    daily_run_time: str = "07:00"
    # Scheduled-runner reliability: bounded retries with doubling backoff
    # (5 min, then 10) for crashed or FAILED attempts. Completed-with-
    # warnings outcomes (incl. DRAFT_REVIEW_REQUIRED) are terminal.
    scheduler_max_retries: int = 2
    scheduler_retry_backoff_minutes: int = 5
    headless_after_initial_auth: bool = True
    max_articles_per_source: int = 30
    # The NY Post's RSS bypasses editorial triage entirely, and at the shared
    # limit it supplied 30 of the first brief's 69 articles (NYT had 3). A
    # tighter cap keeps the five papers in balance.
    ny_post_max_articles: int = 10
    max_total_articles: int = 120
    brief_target_min_words: int = 3000
    brief_target_max_words: int = 3800
    # RSS mode works from feed abstracts, not articles: a shorter, honest
    # brief replaces the full-text length targets (and scorecard band).
    rss_brief_target_min_words: int = 900
    rss_brief_target_max_words: int = 1800
    # "narrative": one Opus-written article with takeaways (the default the
    # user asked for). "digest": the deterministic eleven-section format,
    # which also remains the degraded-mode and failure fallback.
    brief_style: Literal["narrative", "digest"] = "narrative"
    # How many ranked clusters the brief writes about; the rest are counted
    # as reviewed. 8 to 12 is the editorial target.
    brief_max_story_clusters: int = 12
    # Representation floor: every source with extracted articles contributes
    # at least this many covered clusters (its best-ranked ones are promoted
    # past the budget when necessary). Two, so a paper's presence is not a
    # single token story (AI review #3).
    brief_min_clusters_per_source: int = 2
    # Publication gate: a HEALTHY source delivering fewer extracted articles
    # than this marks the brief DRAFT_REVIEW_REQUIRED — a five-paper brief
    # built on two NYT articles is not publishable (AI review, 07-28).
    # Sources that failed outright are exempt: they are disclosed instead.
    publish_min_articles_per_source: int = 3
    # A five-paper brief that silently becomes a one-paper brief must not
    # publish (2026-08-04: an expired Factiva session took out four papers
    # and the edition still shipped with "No blockers"). Sources that failed
    # are disclosed rather than blocking individually, but too few
    # DELIVERING sources drafts the brief for a human look.
    publish_min_sources: int = 3
    reading_words_per_minute: int = 220
    # Clustering: pairwise similarity (0.6·lexical cosine + 0.4·entity
    # overlap) at or above this joins two articles into one story. The first
    # live corpus produced 63 clusters from 69 articles at 0.22 — real
    # cross-paper coverage of one event words its headlines differently.
    cluster_same_event_threshold: float = 0.18
    cluster_ambiguous_low: float = 0.12

    enable_email: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    # STARTTLS is required for real providers (Gmail: smtp.gmail.com:587).
    # Only disable for a local test sink that speaks plain SMTP.
    smtp_starttls: bool = True
    smtp_username: str = ""
    smtp_password: SecretStr = SecretStr("")
    email_from: str = ""
    # Comma-separated list of recipients.
    email_to: str = ""

    # Optional website mirror (Vercel reader site). The site only ever
    # receives finished, gate-approved brief HTML; all collection, LLM work,
    # and credentials stay local. The upload token is a shared secret with
    # the site's /api/upload and /api/subscribers endpoints.
    enable_web_publish: bool = False
    web_publish_url: str = ""
    web_upload_token: SecretStr = SecretStr("")

    # Optional, disabled-by-default scripted-login fallback. The supported
    # authentication path is the persistent browser profile (auth-init).
    ut_eid: str = ""
    ut_password: SecretStr = SecretStr("")
    allow_env_password_login: bool = False

    request_timeout_seconds: float = 30.0
    per_source_delay_seconds: float = 2.0
    ranking_weights: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_RANKING_WEIGHTS))

    @field_validator("daily_run_time")
    @classmethod
    def _validate_run_time(cls, v: str) -> str:
        parts = v.split(":")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            raise ValueError("DAILY_RUN_TIME must be HH:MM")
        hh, mm = int(parts[0]), int(parts[1])
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            raise ValueError("DAILY_RUN_TIME must be a valid HH:MM time")
        return f"{hh:02d}:{mm:02d}"

    @property
    def resolved_anthropic_model(self) -> str:
        return self.anthropic_model or DEFAULT_ANTHROPIC_MODEL

    @property
    def resolved_openai_model(self) -> str:
        return self.openai_model or DEFAULT_OPENAI_MODEL

    @property
    def active_model(self) -> str:
        if self.llm_provider == "claude_cli":
            return self.claude_model or "claude-code-default"
        if self.llm_provider == "anthropic":
            return self.resolved_anthropic_model
        if self.llm_provider == "openai":
            return self.resolved_openai_model
        if self.llm_provider == "offline":
            return "extractive (no LLM)"
        return "mock-model"

    @property
    def factiva_publication_keys(self) -> list[str]:
        from app.collectors.factiva_config import resolve_publication_keys

        return resolve_publication_keys(self.factiva_publications)

    @property
    def factiva_section_list(self) -> list[str]:
        return [s.strip() for s in self.factiva_sections.split(",") if s.strip()]

    def direct_enabled(self, source_name: str) -> bool:
        """Whether a per-publisher direct adapter is enabled.

        In factiva_primary mode the four Factiva-backed publications are off
        unless explicitly re-enabled, so no direct request is ever made for
        them (notably NYTimes.com, which blocks automated sign-in).
        """
        if self.ingestion_mode == "direct_only":
            return True  # legacy mode: every per-publisher adapter runs
        flags = {
            "wsj": self.enable_direct_wsj,
            "ny_times": self.enable_direct_nyt,
            "washington_post": self.enable_direct_wapo,
            "financial_times": self.enable_direct_ft,
            "ny_post": self.enable_direct_nypost,
        }
        return flags.get(source_name, False)

    def secret_values(self) -> list[str]:
        """Secret strings that must be redacted from any log output."""
        values = [
            self.anthropic_api_key.get_secret_value(),
            self.openai_api_key.get_secret_value(),
            self.smtp_password.get_secret_value(),
            self.ut_password.get_secret_value(),
            self.web_upload_token.get_secret_value(),
        ]
        return [v for v in values if v]

    def ensure_directories(self) -> None:
        for d in (
            self.browser_profile_dir,
            self.auth_dir,
            self.output_dir,
            self.reports_dir,
            self.alerts_dir,
            self.temp_dir,
            self.cache_dir,
            self.lock_dir,
            Path("data"),
            Path("logs"),
        ):
            (PROJECT_ROOT / d if not d.is_absolute() else d).mkdir(parents=True, exist_ok=True)

    def resolve(self, p: Path) -> Path:
        return p if p.is_absolute() else PROJECT_ROOT / p


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
