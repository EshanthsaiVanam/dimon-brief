# Factiva collector (primary ingestion)

## Why Factiva

Four of the five publications — Wall Street Journal, New York Times,
Washington Post, and Financial Times — are collected through **Factiva**,
using your UT Austin library access, instead of four separate publisher
logins. This means one authenticated session instead of four, uniform article
metadata and full text, and no automated sign-in against publisher sites.
(NYTimes.com in particular returned a suspected-robot block during manual
sign-in, so direct NYT access is disabled by design.)

New York Post continues to use its existing direct adapter, unchanged.

```
FactivaCollector (one session, one login)
├── Wall Street Journal   → source "wsj"
├── New York Times        → source "ny_times"
├── Washington Post       → source "washington_post"
└── Financial Times       → source "financial_times"

NYPostCollector (direct RSS)
└── New York Post         → source "ny_post"
```

The database, dashboard, clustering, and briefing continue treating these as
**five separate publications**. Factiva is the transport, not a publication.

## Authentication (UT Austin + EZproxy + Duo)

Two URLs govern the flow:

| Setting | Value | Used by |
|---|---|---|
| `FACTIVA_ENTRY_URL` | `https://guides.lib.utexas.edu/db/144` | the start of EVERY session (redirects by itself through UT SSO/Duo to Factiva Search) |
| `FACTIVA_START_URL` | `https://global-factiva-com.ezproxy.lib.utexas.edu/sb/SimpleSearch.aspx?NAPC=p` | Factiva Home = the Newsstand, opened after sign-in (WSJ/NYT/WaPo) |
| `FACTIVA_SEARCH_URL` | `https://global-factiva-com.ezproxy.lib.utexas.edu/sb/default.aspx?NAPC=S` | the FT's source-restricted search |

```powershell
uv run python -m app.cli auth-init --source factiva
```

A visible browser opens the **UT Libraries database page** in your persistent
profile (`data/browser-profile/`), finds the Factiva access link by its
visible text / accessible label, and clicks it. You then complete UT sign-in
and approve Duo **yourself** while the tool waits (up to 10 minutes) for the
browser to land on Factiva through `ezproxy.lib.utexas.edu`. If EZproxy drops
you elsewhere on that host, the tool navigates once to `FACTIVA_START_URL`.
It reports success or failure explicitly, then you close the window to save
the session.

If the access link cannot be found automatically, the tool says so and asks
you to click it yourself — it never guesses at form fields.

Scheduled runs and `doctor --source factiva` skip the UT page entirely and
open `FACTIVA_START_URL` directly with the saved profile.

### Why the session must be saved explicitly

UT's Shibboleth IdP and EZproxy issue **session cookies** (no expiry date).
Chromium holds those in memory and discards them when the browser closes, so
the persistent profile alone does *not* carry the login into the next process
— the following run gets redirected to
`enterprise.login.utexas.edu/idp/profile/SAML2/…`.

`auth-init` therefore snapshots Playwright's `storage_state` (which serializes
session cookies) to `data/auth/factiva_state.json` — immediately on success
and periodically while the window stays open — and collection runs seed those
cookies back into the browser context before navigating. The file is
git-ignored, agent-read-denied, written owner-only, and its contents are never
logged; only counts and hostnames appear in output.

UT sessions still expire server-side after a few hours, so periodic
`auth-init --source factiva` remains necessary.

### How the session is verified

Factiva can arrive in a new tab or a popup, and EZproxy rewrites hostnames, so
verification never relies on "the URL of the page we navigated":

1. **Every open page** in the browser context is inspected, not just the first.
2. The page **actually displaying Factiva** is selected — scored on hostname,
   Factiva UI markers (branding, Newsstand, source/publication controls, the
   `/Pages/…` shell), and page kind.
3. Redirects and the client-rendered app are given time to settle.
4. Only the sanitized **`host/path`** of each page is logged or displayed —
   never query strings, cookies, or tokens.

A hostname that differs from `FACTIVA_START_URL` is **not** a failure: the
canonical `snapshot-factiva-com.ezproxy.lib.utexas.edu`, any other UT EZproxy
host naming Factiva (e.g. `global-factiva-com.ezproxy.lib.utexas.edu`), and
Factiva's own hosts are all accepted.

| Outcome | Meaning |
|---|---|
| `AUTHENTICATED` | Factiva is loaded and its layout is recognized |
| `LAYOUT_CHANGED` | Signed in, but this Factiva view is unfamiliar — a selector problem, **not** an auth problem |
| `AUTH_REQUIRED` | Genuine wall only: UT SSO, EZproxy login, the UT database page, or an explicit sign-in page |
| `UNREACHABLE` | No open page resembled Factiva or a sign-in page |

`doctor --source factiva` prints the full diagnostic: page count, sanitized
host/path per page, which page was selected as Factiva, and the resulting
classification.

The application never stores, reads, or transmits your UT EID, password, or
Duo codes, never approves Duo for you, and never adds Factiva credential
variables to `.env`. Scheduled runs simply reuse the saved session.

When the session expires, every Factiva-backed publication reports
`AUTH_REQUIRED` with a message naming the fix, and **New York Post still
runs** — you get a four-of-five brief that discloses the missing titles.

## What a run does

1. Open `FACTIVA_ENTRY_URL`. It redirects on its own; the stored UT
   credentials fill the SSO form if one appears, and Duo is waited on (one
   extension) but never touched — an unapproved prompt stops the source and
   emails a "Duo approval needed" alert once a day. The redirect lands on
   Search; the run then opens `FACTIVA_START_URL` (Home = the Newsstand).
2. Locate each configured publication column by its visible name, following
   the carousel when a title is not on the first page. Titles with no column
   at all are collected by search instead — see *Financial Times by search*.
3. Select the newest edition on or before today from the date control.
4. For each desired section (`FACTIVA_SECTIONS`, default *Front Page* and
   *Business & Finance*), switch the section control and read the listings;
   follow **View All** with bounded pagination when more articles exist.
5. Deduplicate listings.
6. **Stage 2 — Claude selection** (metadata only, `sonnet`): each listing is
   classified `must_include` / `likely_include` / `optional` / `exclude` with
   an importance score, category, reason, and event group.
7. Retrieve **full text only for selected listings** (~12–20 per publication,
   capped by `FACTIVA_MAX_SELECTED_ARTICLES_PER_PUBLICATION`).
8. Hand the articles to the existing pipeline: normalization → dedup →
   summary batching → clustering → synthesis → ranking → composition →
   citation validation → persistence and dashboard.

Section names differ per title (NYT says *Business*, FT says *Companies &
Markets*), so each publication config declares aliases and the collector falls
back gracefully; a genuinely missing section is reported, not fatal.

## Financial Times by search

This account's Newsstand carries columns for the Wall Street Journal, New York
Times, and Washington Post — but not the FT. The FT is therefore collected the
way you would collect it by hand: the Search Builder, with the query restricted
to FT source codes (`rst=ftfta or rst=ftcom`), limited to
`FACTIVA_SEARCH_DATE_RANGE` (default *In the last day*) and sorted newest
first. From there it rejoins the same path as every other title — dedupe,
Claude selection, full text for selected listings only.

A search results page is not scoped to one publication, so attribution is
verified rather than assumed. Each row's own text — the smallest block holding
that headline and no other, not the surrounding list — must name the
Financial Times. Rows that name another paper are dropped, and so are rows
that name nothing at all.

That last rule matters more than it looks. Factiva indexes thousands of
sources and this app recognizes four by name, so a row from a newswire or a
sister title is indistinguishable from a row whose source simply did not
render. Keeping "the leftovers on an otherwise clean page" would quietly
credit wire copy to the FT the first time a source restriction failed to
apply. Losing a few genuine rows is recoverable; publishing another outlet's
journalism under a masthead is not. When nothing is attributable the run
reports why and the FT is disclosed as missing, exactly like an expired
session.

Restrictions that fail to apply are reported too: if the date range or sort
cannot be set, or submitting the query does not open a results page, that
appears in the run report rather than silently widening the search. The
Newsstand is restored afterwards, so a results page can never be read as the
next publication's column.

### Bot detection on search

Factiva runs a reCAPTCHA on its search results that the Newsstand does not
have. It is detected and **never touched** — not clicked, not solved, not
worked around. Its presence alongside real results means the session is being
scored invisibly, which is normal and fine. A challenge standing *in place of*
results stops the source immediately with `ACCESS_DENIED`, with no retry: open
Factiva in a browser and run one search by hand to clear it.

This is also why the search runs once per day with the same pacing as every
other request, and why `FACTIVA_SEARCH_MAX_RESULTS` is bounded.

Relevant settings: `FACTIVA_SEARCH_URL`, `FACTIVA_SEARCH_DATE_RANGE`,
`FACTIVA_SEARCH_SORT`, `FACTIVA_SEARCH_MAX_RESULTS`, and
`FACTIVA_FT_SOURCE_CODES` to override the source codes if Factiva renames
them. Source codes are public identifiers, not credentials.

## Selection policy

Prioritized: markets, the economy, the Fed and central banks, banking, major
companies, M&A, technology and AI, US economic policy, geopolitics,
international developments, systemic risks, and major front-page developments
of national consequence even when they are not financial.

Excluded: sports, celebrity and entertainment, lifestyle and recipes, purely
local stories, repetitive minor updates, low-value opinion, promotional
content. Opinion is included only when genuinely influential and stays
labeled as opinion throughout the brief.

The cap is a ceiling, never a quota — a thin news day produces fewer
articles rather than padded ones. Front-page `must_include` stories are never
dropped to satisfy the cap.

## Deduplication

Listings are collapsed on the most reliable key available, in order:

1. Factiva document ID (accession number)
2. Canonical publisher URL (session parameters stripped)
3. Normalized publication + headline + date
4. Content hash, after extraction (the existing pipeline stage)

Front-page placement wins when the same story appears in two sections.
Articles from **different publications are never merged here** — cross-
publication grouping is the clustering stage's job, and that comparison is
what the brief's framing section is built from.

## Full-text extraction

Extracted per article: publication, headline, byline, date, section, article
type, body text, Factiva document ID, Factiva URL, publisher URL when
supplied, and word count. Navigation, search controls, related-results
panels, download/print tools, copyright boilerplate, and repeated metadata
are stripped; paragraph boundaries are preserved.

Rejected safely (never stored as an article): login and UT SSO pages, CAPTCHA
or access-denied pages, search-result pages, empty or media-only pages, and
truncated previews. Full text remains temporary and is purged by the existing
retention system (`TEMP_ARTICLE_RETENTION_HOURS`).

## Model routing

| Stage | Default | Why |
|---|---|---|
| Factiva listing selection | `sonnet` | High-volume triage from headlines |
| Article summaries | `sonnet` | Bounded, well-specified extraction |
| Cross-publication synthesis | `opus` | Framing comparison needs judgment |
| Brief composition | `opus` | The 15–20 minute read is the product |
| Editorial review | `sonnet` | Checking against supplied records |

Set any stage to `opus` in `.env`; setting all of them to `opus` works but
consumes your Claude Max allowance considerably faster. The resolved model is
part of every cache key, so changing one stage regenerates only that stage.

## Verification (graduated live test)

The adapter is **VERIFIED** — promoted 2026-07-30 after all of the steps
below succeeded live many times over (production runs 13–21, including
automatic SSO re-login and full five-paper collection). The procedure stays
documented because it is the recovery path whenever Factiva changes its
markup and a section stops matching:

```powershell
# 1. Sign in: the UT database page opens and the Factiva link is clicked for
#    you; complete UT sign-in + Duo yourself and wait for the confirmation.
uv run python -m app.cli auth-init --source factiva

# 2. Confirm the saved session reaches the Newsstand
uv run python -m app.cli doctor --source factiva

# 3. Metadata-only dry run: sections, edition dates, listing/selection counts.
#    No article text is retrieved.
uv run python -m app.cli run-source factiva --dry-run

# 4. Limited extraction: at most two full articles per publication
uv run python -m app.cli run-source factiva --limit 2

# 5. Only after that: the full daily pipeline
uv run python -m app.cli run-daily
```

If step 3 reports zero listings or missing sections, the live DOM differs
from the tolerant defaults — report what the dry run printed (section names,
counts) and the selectors can be adjusted with a fixture test first.

## Failure behavior

| Situation | Result |
|---|---|
| Session expired → redirect to UT SSO / EZproxy login | All four Factiva titles `AUTH_REQUIRED`; NY Post continues |
| Redirect back to the UT Libraries database page | Same — `AUTH_REQUIRED` (no EZproxy session) |
| CAPTCHA or access-denied | Stops immediately, `ACCESS_DENIED`, no retry, no bypass |
| Publication column missing | Only that title reports `SOURCE_LAYOUT_CHANGED` |
| Section missing | Recorded and skipped; other sections still collected |
| Unrecognizable Newsstand | `SOURCE_LAYOUT_CHANGED` with a clear message |
| Claude selection unavailable | Deterministic front-page-first fallback |
| Article page rejected | Skipped with a reason; the run continues |

## Compliance

This drives only the controls a signed-in user would click, at a configurable
pace (`FACTIVA_PAGE_DELAY_SECONDS`, one page at a time). It never bypasses
paywalls, never solves challenges, never automates Duo, never uses stealth
plugins or proxy rotation, and never redistributes article text. Access is
your own UT Austin entitlement; your library's terms of use apply, including
the restriction to personal, non-commercial research use.
