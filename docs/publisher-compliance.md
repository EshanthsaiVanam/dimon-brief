# Publisher compliance

This tool exists to help one person read publications **they already pay for**.
The rules below are enforced in code and are hard constraints on any future
change (see AGENTS.md).

## Primary access route: Factiva via UT Austin

WSJ, New York Times, Washington Post, and Financial Times are read through
**Factiva under the user's UT Austin library entitlement** rather than through
four publisher logins. The tool drives only the controls a signed-in user
would click (section and date dropdowns, article links, "View All"), at a
configurable pace with one page at a time. Your library's terms of use apply
in full, including the restriction to personal, non-commercial research use
and the prohibition on systematic downloading or redistribution — the tool
retrieves roughly 12–20 selected articles per publication per day, stores
their text only temporarily, and redistributes nothing.

## What the tool does

- Discovers stories via **official public RSS feeds** wherever available — the
  least invasive method publishers themselves provide.
- Retrieves subscriber articles through the **user's own authenticated browser
  session**, exactly as the user would in person, at a polite pace
  (configurable delay, bounded article counts, bounded retries).
- Stores full text **temporarily** (default 24h) solely to summarize it, then
  purges it. Permanent records are metadata, hashes, summaries, and the brief.
- Summarization sends extracted article text to Anthropic's Claude under the
  user's own subscription — the same processing as the user pasting an article
  they are licensed to read into Claude directly. Prompts never contain
  credentials, cookies, or publisher session data, and runtime prompt
  workspaces are deleted immediately after each call.
- Links every brief item back to the **original article** on the publisher's
  site — the brief drives traffic to the sources, not away from them.

## What the tool never does

- Never bypasses paywalls, CAPTCHAs, bot challenges, Duo/MFA, robots
  restrictions, or rate limits — these are detected and reported as statuses.
- Never rotates proxies, spoofs identity, or uses stealth automation.
- Never uses cached third-party copies to dodge access controls.
- Never republishes or redistributes full article text; the email option sends
  the generated brief (summaries + links), not articles.
- Never archives full articles permanently.
- Never presents opinion as reporting, or a failed source as reviewed.

## Publisher-specific notes

- **NYT / WaPo / WSJ (Dow Jones)** publish RSS feeds intended for personal,
  non-commercial use; article bodies remain subscriber-gated and are fetched
  only through the user's session.
- **FT** licenses (especially institutional/UT access) restrict automated
  collection tightly. The adapter stays conservative: if feeds or pages resist
  automation, it stops and suggests the manual-import fallback rather than
  escalating. Review your specific license terms before enabling FT collection.
- **NY Post** content is largely free-to-read with public feeds.

## Quotation policy

Briefs synthesize and attribute; they avoid quotations unless necessary and
never include long verbatim excerpts. Distinctive analysis is attributed to the
publication that produced it.

## Your responsibilities

- Maintain active subscriptions/institutional access for every enabled source.
- Treat publisher terms and institutional license restrictions as binding —
  disable a source (dashboard → Sources, or remove it from `COLLECTOR_CLASSES`)
  if your access terms do not permit personal automation.
- Keep the tool personal and local; do not forward briefs broadly.
