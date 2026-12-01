# ADR 0003 — RSS-first discovery, browser-only retrieval

**Status:** accepted (2026-07-27)

## Decision

Discovery uses official public RSS feeds as the primary method for all five
sources; the authenticated browser is used for retrieval of subscriber article
bodies (and as a homepage-discovery fallback). Rationale:

- RSS is the least invasive permitted interface — publishers provide it for
  exactly this use.
- It yields structured metadata (headline, section, timestamp) without parsing
  brittle homepage DOMs; feed position approximates prominence.
- It concentrates the fragile, terms-sensitive surface (subscriber HTML) into
  one code path (`BrowserFetcher`) with uniform access-wall detection.

## Consequences

- Homepage-prominence signal is approximated by feed position until a
  homepage-parsing fallback is verified per source.
- If a publisher retires its feeds, the adapter reports SOURCE_LAYOUT_CHANGED
  and the feed list is updated — never replaced by aggressive scraping.
