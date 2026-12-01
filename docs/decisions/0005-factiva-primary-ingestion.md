# ADR 0005 — Factiva as the primary ingestion route

**Status:** accepted (2026-07-27)

## Context

Four publisher logins meant four fragile sessions, four paywall surfaces, and
four sets of layout risk. NYTimes.com additionally returned a suspected-robot
block during manual authentication, making direct NYT collection unusable. The
user has UT Austin access to Factiva, which carries all four titles behind one
institutional sign-in.

## Decisions

1. **One shared Factiva engine, four logical publications.** `FactivaCollector`
   runs once per day; four `FactivaPublicationCollector` views expose it to the
   pipeline. The database, clustering, ranking, and briefing keep treating
   WSJ / NYT / Washington Post / FT as separate publications — cross-publication
   framing comparison is the product, so the transport must not merge them.
2. **Canonical source names unchanged** (`ny_times`, not `nyt`), with the short
   config keys accepted as aliases, so existing briefs, dashboard labels, and
   cluster history stay continuous.
3. **Two-stage ingestion.** Listings (metadata) are collected first and triaged
   by Claude on a cheap model; full text is retrieved only for selected
   articles. This bounds both Factiva page loads and Claude usage, and keeps
   article bodies out of the triage prompt entirely.
4. **Tolerant, multi-strategy parsing with explicit layout reporting.** The
   authenticated Factiva DOM could not be inspected during development (it
   needs the user's UT SSO + Duo), so selectors prefer semantic signals —
   visible publication names, `<select>` option text, document identifiers —
   and an unrecognizable page yields `SOURCE_LAYOUT_CHANGED` rather than a
   guess. `--dry-run` reports what was actually found so selectors can be
   corrected against a fixture before any live collection.
5. **Blocking pages stop that source, full stop.** Login, UT SSO, CAPTCHA, and
   access-denied pages are detected and reported (`AUTH_REQUIRED` /
   `ACCESS_DENIED`) with no retry, no bypass, and no stealth automation.
6. **Failure isolation by design.** A Factiva session failure marks all four of
   its publications and leaves New York Post untouched; a missing column or
   section affects only that title.
7. **Per-task Claude models.** Triage/summaries/review on `sonnet`, synthesis
   and composition on `opus`, with the resolved model folded into cache keys so
   changing one stage regenerates only that stage.
8. **Direct adapters retained but disabled**, not deleted: `direct_only` mode
   restores the previous behavior, and NY Post's adapter is untouched.
