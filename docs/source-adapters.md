# Source adapters

Every adapter subclasses `BaseCollector` (`app/collectors/base.py`) and reports
one of these verification labels (also shown on the dashboard Sources page):

- **VERIFIED** — exercised against the live site with an authorized session.
- **PARTIALLY_VERIFIED** — discovery verified live; retrieval not yet.
- **UNVERIFIED_PENDING_USER_AUTH** — implemented and fixture-tested, but not
  yet run against the live site with your session.

## Current status

Default ingestion is **`INGESTION_MODE=factiva_primary`**: four publications
arrive through one Factiva session, New York Post through its direct adapter.

| Source | Ingestion (default) | Label | Notes |
|---|---|---|---|
| Wall Street Journal | **Factiva** | VERIFIED | Front Page + Business & Finance; live-proven 2026-07-28/29 |
| New York Times | **Factiva** | VERIFIED | Direct site disabled — it blocked automated sign-in |
| Washington Post | **Factiva** | VERIFIED | Section alias "Business"; World section depth is open item 11 |
| Financial Times | **Factiva** | VERIFIED | Source search + client-side recency sort |
| New York Post | **Direct** (RSS) | VERIFIED | Claude listing triage; unaffected by Factiva failures |

See [factiva-collector.md](factiva-collector.md) for the Factiva flow,
selection policy, and the graduated live-verification procedure.

### Legacy direct adapters (kept, disabled by default)

The per-publisher adapters below still exist and are re-enabled with
`ENABLE_DIRECT_WSJ/NYT/WAPO/FT=true` or `INGESTION_MODE=direct_only`.

| Source | Discovery | Article retrieval |
|---|---|---|
| Washington Post | Public RSS (feeds.washingtonpost.com) | Authenticated browser profile |
| New York Times | Public RSS (rss.nytimes.com) | Authenticated browser profile (**blocked in practice**) |
| Wall Street Journal | Public Dow Jones RSS | Authenticated browser profile |
| Financial Times | ft.com RSS endpoints (availability varies) | Authenticated browser profile |

The labels flip to VERIFIED only after you run `run-source <name>` successfully
against your authorized session — never claim otherwise (AGENTS.md rule).

## Layered discovery order (all adapters)

1. Official RSS/API where available and permitted (least invasive).
2. Homepage/sections through the authenticated local browser.
3. Accessible newsletters or edition pages.
4. Manual import fallback.
5. Skip the source with a clearly reported reason.

## Safe-failure contract

- Paywall/login/challenge/429 → detected, categorized (`AUTH_REQUIRED`,
  `ACCESS_DENIED`, `RATE_LIMITED`), never bypassed.
- ≥3 consecutive walled articles with zero successes → stop contacting the
  source this run and mark `AUTH_REQUIRED`.
- Empty discovery → `SOURCE_LAYOUT_CHANGED` (feeds moved; update the adapter).
- Any exception → `NETWORK_FAILED` with a redacted message; run continues.

## First live run checklist (per source)

1. `uv run python -m app.cli auth-init --source <name>` and sign in.
2. `uv run python -m app.cli run-source <name>`.
3. If discovery returns nothing: verify the feed URLs in the adapter still
   resolve (publishers move feeds); update `rss_feeds` accordingly.
4. If extraction quality is poor for a layout, capture a **synthetic** page
   mimicking the structure into `tests/fixtures/` and adjust
   `app/extraction/extractor.py` gates — never commit real article text.
5. Update the adapter's `verification_label` and this table.

## Adding a new source

Create `app/collectors/<name>.py` subclassing `BaseCollector` with
`source_name`, `display_name`, `homepage_url`, `rss_feeds`, register it in
`app/collectors/__init__.py::COLLECTOR_CLASSES`, and add fixture tests in
`tests/integration/test_collectors.py`.
