# CLAUDE.md — Dimon Brief

Local-first daily news briefing app. It collects the day's most important
stories from five publications (NY Post, Washington Post, NY Times, WSJ, FT),
clusters and ranks them, compares framing, and generates one brief (Markdown +
HTML + local dashboard). Two collectors: `rss` (default — public feeds, no
credentials, a light brief from abstracts) and `factiva` (full text through the
user's own institutional access). Two everyday providers: `offline` (default —
extractive, no LLM) and `claude_cli`.

## Security rules (identical to AGENTS.md — hard constraints)

- Never read `.env` (only `.env.example`), browser profiles (`data/browser-profile/`),
  `data/auth/`, `data/temp/` (including `data/temp/claude-runtime/`), logs, or DB files.
- Never print/log/commit secrets. Never send cookies/headers/credentials to an LLM.
- Never bypass paywalls, CAPTCHAs, Duo/MFA, rate limits, or robots restrictions.
- Never add stealth automation, proxy rotation, or identity spoofing.
- Never commit real article text — synthetic fixtures only.
- Never weaken `.gitignore`, `.claude/settings.json`, or pre-commit secret scanning.
- Claude CLI provider: never read Claude credential storage, never automate
  claude.ai, never pass article content via argv, never log Claude auth data
  (only sanitized logged_in + subscription type from `claude auth status`),
  never re-enable paid-API fallback, never add Claude credential env vars.
- Factiva: institutional credentials live only in the OS keyring (user-entered via
  `auth-store`; never in `.env`/argv/logs/LLM payloads;
  read only when the browser driver fills the institution's SSO form). Never store or
  automate Duo — an interactive Duo challenge stops the source. Never bypass
  CAPTCHA/access-denied pages (report and stop); no stealth automation; never
  commit real Factiva HTML or article text; keep direct NYT collection
  disabled; a Factiva failure must not affect New York Post.

## Architecture

- `app/config.py` — pydantic-settings; loads `.env` at runtime; never logs secrets.
- `app/logging_setup.py` — structured logging with a redaction filter.
- `app/database/` — SQLAlchemy 2 models, session helpers; Alembic in `migrations/`.
- `app/domain/` — Pydantic v2 domain models & enums (ErrorCategory, AuthStatus...).
- `app/collectors/` — `rss.py` is the default ingestion path: public feeds
  only, feed abstract as article text, no article page ever requested.
  `factiva*.py` (COLLECTOR=factiva): one shared
  authenticated Factiva session feeding four publication views
  (wsj, ny_times, washington_post, financial_times). `factiva_parser.py` is
  pure HTML→data and fixture-tested; `factiva_config.py` holds section
  aliases; `factiva_browser.py` is the Playwright driver. Direct per-publisher
  adapters remain for New York Post (default) and, disabled, the rest.
- `app/extraction/` — trafilatura-based extraction + quality gates.
- `app/normalization/` — URL/headline normalization, content hashing.
- `app/clustering/` — dedup + hybrid clustering (entities, lexical cosine, time window).
- `app/ranking/` — transparent weighted scoring, weights configurable.
- `app/llm/` — provider abstraction (claude_cli/anthropic/openai/mock), cache,
  token accounting. `offline.py` (default) is the
  extractive no-LLM provider; `claude_cli.py` runs the locally
  authenticated Claude Code CLI: stdin prompts, isolated workspace under
  `data/temp/claude-runtime/`, tools disabled, no session persistence;
  `claude_capabilities.py` detects installed-CLI flags; `claude_errors.py`
  classifies failures (usage limit, auth, timeout...).
- `app/summarization/batch.py` — batched article summaries + cluster syntheses
  with per-item cache granularity (batch boundaries never invalidate caches).
- `app/summarization/selection.py` — Claude triage of Factiva listings
  (metadata only) before any full text is retrieved; cached per listing.
- Model routing: `provider.model_for(task)` → sonnet for selection/summaries/
  review, opus for synthesis/composition. The model is part of cache keys.
- `app/briefing/review.py` — final editorial review (structured findings, one
  bounded correction); `app/briefing/fallback.py` — deterministic degraded-mode
  synthesis.
- `app/summarization/` — staged pipeline (facts → summary → cluster synthesis → framing).
- `app/briefing/` — composer, citation validator, Markdown/HTML rendering.
- `app/delivery/` — optional SMTP email.
- `app/scheduler/` — APScheduler + overlap lock.
- `app/api/` — FastAPI dashboard (Jinja + htmx).
- `app/cli.py` — all commands.
- `app/pipeline.py` — daily-run orchestrator.

## Commands

```
uv run python -m app.cli setup          # create data dirs, init DB
uv run python -m app.cli auth-init      # visible browser for manual sign-in
uv run python -m app.cli doctor         # environment/config health check
uv run python -m app.cli run-daily      # full pipeline once
uv run python -m app.cli run-source wsj # one source only
uv run python -m app.cli generate-brief # brief from already-collected articles
uv run python -m app.cli purge-expired  # delete expired temp article text
uv run python -m app.cli serve          # dashboard at http://127.0.0.1:8770
```

## Quality gates

- `uv run pytest` — must pass; core-logic coverage target ≥ 80%.
- `uv run ruff check .` and `uv run ruff format --check .`
- `uv run mypy app`
- `uv run pre-commit run --all-files` (includes detect-secrets)

## Key behaviors to preserve

- One source failing (AUTH_REQUIRED etc.) must not stop the run; the brief must
  disclose missing sources honestly.
- Idempotent reruns: same-day rerun updates rather than duplicates.
- Temporary article text purged after `TEMP_ARTICLE_RETENTION_HOURS`.
- Citation validation gates publishing; failures mark the brief DRAFT_REVIEW_REQUIRED.
