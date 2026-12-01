# Architecture

## Data flow

```
Factiva (UT session)                     NY Post RSS
   │ Newsstand → sections → listings         │
   │ → Claude triage (sonnet)                │
   │ → full text for selected only           │
   ▼                                          ▼
┌─ collectors/ ───────────────────────────────────┐
│ wsj · ny_times · washington_post ·              │  a failing source
│ financial_times   (all via one Factiva session) │  degrades, never
│ ny_post           (direct adapter)              │  aborts the run
└──────────┬──────────────────────────────────────┘
           ▼
   extraction/  trafilatura + quality gates (reject nav-dominated/short text)
           ▼
   normalization/  canonical URLs, normalized headlines, SHA-256 content hash
           ▼
   clustering/  exact dedup → single-linkage clustering
                (60% lexical cosine + 40% entity overlap, 48h window,
                 ambiguous band adjudicated by LLM)
           ▼
   summarization/  staged LLM pipeline (per-article facts+summary →
                   cross-source synthesis → framing comparison), cached by
                   (content hash, task, model, prompt version)
           ▼
   ranking/  transparent weighted signals (stored per cluster, configurable)
           ▼
   briefing/  composer (11 sections, adaptive depth to hit 3000–3800 words)
              → citation validator (gate) → Markdown + HTML render
           ▼
   database (SQLite) + data/briefs/ + dashboard (FastAPI/Jinja) + optional email
```

## Key components

- **`app/pipeline.py`** — the orchestrator (`run_daily`). Owns run records,
  persistence, idempotency (articles keyed by content hash; one brief per date).
- **`app/collectors/factiva*.py`** — the default ingestion path. One
  authenticated Factiva session (`factiva.py::FactivaCollector`) feeds four
  publication views that the pipeline consumes like any other collector;
  `factiva_parser.py` is pure HTML→data (fully fixture-tested),
  `factiva_config.py` holds per-publication section aliases, and
  `factiva_browser.py` is the Playwright driver. Two-stage ingestion:
  metadata listings → Claude triage (`app/summarization/selection.py`) →
  full text for selected articles only. See
  [factiva-collector.md](factiva-collector.md).
- **`app/collectors/base.py`** — `BaseCollector` implements RSS discovery,
  pacing, retry, access-wall *detection* (never bypass), and safe failure.
  Fetchers are injected: `HttpxFetcher` for public feeds, `BrowserFetcher`
  (Playwright persistent profile) for subscriber pages, fakes for tests.
- **`app/llm/`** — one `LLMProvider` interface; **Claude CLI (default)**,
  Anthropic, OpenAI, and Mock implementations; structured output via
  JSON-schema prompt + Pydantic validation + bounded retry; DB-backed response
  cache; token accounting; pre-send redaction check that refuses prompts
  containing likely secrets. The Claude CLI provider
  (`claude_cli.py` + `claude_capabilities.py` + `claude_errors.py`) runs the
  locally authenticated `claude` executable: capability-detected flags, stdin
  prompt transport, isolated empty workspace under
  `data/temp/claude-runtime/`, tools disabled, process-tree termination,
  subscription billing (cost $0, official token counts only). See
  [claude-cli-provider.md](claude-cli-provider.md).
- **`app/summarization/batch.py`** — batched article summaries and cluster
  syntheses with item-level cache granularity: cached items never reach the
  LLM, each validated chunk commits immediately (durable batch-level resume),
  and ID-mapping validation rejects missing/duplicate/unknown items.
- **`app/briefing/review.py` / `fallback.py`** — final editorial review
  (structured findings, at most one bounded correction, re-validated) and the
  deterministic degraded-mode synthesis used when Claude becomes unavailable.
- **Checkpoints** — `collection_runs.checkpoint` records the last completed
  stage (FACTIVA_LISTINGS → FACTIVA_SELECTION → FACTIVA_EXTRACTION →
  COLLECTION → … → PERSISTENCE_COMPLETE); `run-daily --resume` reuses today's
  stored articles, and the caches (listing selections, article summaries,
  cluster syntheses) make the LLM stages resume for free.
- **`app/briefing/validator.py`** — the honesty gate. Any invented URL,
  auth-page citation, undisclosed failed source, or unsupported publication
  claim marks the brief `DRAFT_REVIEW_REQUIRED` instead of publishing.
- **`app/scheduler/`** — APScheduler cron in-process + a filesystem O_EXCL lock
  so scheduled and manual runs can't overlap.

## Idempotency

- Articles: unique `(source_id, content_hash)`; re-collection is a no-op.
- Briefs: one row per `briefing_date`, updated in place; files overwritten.
- LLM: cache keyed by content hash/task/model/prompt version; a same-day rerun
  costs ~zero tokens.

## Retention

Full article text lives ONLY in `temporary_article_content` (and `data/temp/`),
with an `expires_at` stamp. `purge-expired` (run after every pipeline run and
hourly by the scheduler) deletes expired rows/files. Permanent records keep
metadata, hashes, summaries, and the generated briefs.

## Decisions

See `docs/decisions/` for the ADRs (uv+3.12, SQLite, lexical clustering with
LLM adjudication, RSS-first discovery, temp-content retention).
