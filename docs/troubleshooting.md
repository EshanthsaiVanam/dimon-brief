# Troubleshooting

Run `uv run python -m app.cli doctor` first — it checks packages, .env, LLM
keys, the database, the browser profile, and Playwright browsers.

## Common problems

### "A daily run appears to be in progress" (RunLockedError)
A previous run crashed hard or another run is active. If you're sure nothing is
running, delete `data/locks/daily-run.lock` and retry. Locks older than 6 hours
are broken automatically.

### All four of WSJ / NYT / Washington Post / FT show AUTH_REQUIRED
They share one Factiva session, so they fail together — the UT EZproxy session
expired and the request was redirected to UT sign-in. Run
`uv run python -m app.cli auth-init --source factiva`, complete UT sign-in and
Duo, wait for the confirmation, close the window, then
`uv run python -m app.cli run-daily --resume`. New York Post is unaffected and
will already be in today's brief.

### auth-init: "Could not find the Factiva access link automatically"
The UT Libraries page layout changed. Click the Factiva link yourself in the
open browser window — the tool keeps waiting and will still detect the session
once you reach Factiva. If this persists, check
`https://guides.lib.utexas.edu/db/144` still lists Factiva and update
`FACTIVA_ENTRY_URL` if UT moved it.

### doctor redirects to enterprise.login.utexas.edu/idp/... after a good sign-in
UT SSO and EZproxy use session cookies, which Chromium drops when the browser
closes — so the profile alone does not carry the login between processes.
`auth-init` now saves them to `data/auth/factiva_state.json` and collection
restores them. If doctor reports `No saved browser session`, that file has not
been created yet: run `uv run python -m app.cli auth-init --source factiva`
again (with the new build) and watch for `Session saved for scheduled runs`.
To watch the redirect happen, use
`uv run python -m app.cli doctor --source factiva --headed`.

### doctor says AUTH_REQUIRED right after auth-init succeeded
This was a bug (fixed): doctor inspected only the originally opened page and
treated any hostname difference as an auth failure. It now inspects every open
tab/popup, picks the page actually showing Factiva, accepts alternate UT
EZproxy hostnames, and reports `AUTH_REQUIRED` only for a real sign-in
redirect. Run `uv run python -m app.cli doctor --source factiva` to see the
per-page diagnostic (sanitized host/path, selected page, classification).

### doctor says "Factiva is loaded but its layout was not recognized"
Your session is fine — the DOM differs from what the collector expects. Run
`uv run python -m app.cli run-source factiva --dry-run` and send the output;
the selectors need adjusting, not a new login.

### auth-init: "Timed out waiting for the Factiva session"
The browser never reached `ezproxy.lib.utexas.edu` with Factiva. Usually Duo
was not approved, or EZproxy landed on a different resource. Rerun auth-init;
if Factiva itself opens but the check fails, confirm the address bar shows
`snapshot-factiva-com.ezproxy.lib.utexas.edu` and set `FACTIVA_START_URL` to
whatever host UT actually serves.

### Factiva: "publication column not found" / SOURCE_LAYOUT_CHANGED
Factiva's Newsstand layout differs from what the tolerant defaults expect.
Run `uv run python -m app.cli run-source factiva --dry-run` — it prints the
sections and edition dates it actually found per publication without
retrieving any article text. If a title is missing entirely it may be on a
later carousel page (raise `FACTIVA_MAX_CAROUSEL_PAGES`) or named differently
(add an alias in `app/collectors/factiva_config.py`).

### Factiva: a section is listed as missing
Section names vary per publication (NYT uses "Business", FT uses "Companies &
Markets"). The run continues with the sections it did find. Add the label you
see in Factiva to that publication's `section_aliases`.

### Factiva: CAPTCHA or access-denied page
The collector stops immediately and does not retry — by design, it never
attempts to solve or bypass a challenge. Open Factiva manually in a normal
browser, confirm your UT access works, then rerun.

### Factiva: zero listings but sections were found
The listing rows did not match the link heuristics. Use `--dry-run` to see the
counts, then adjust the parser with a synthetic fixture test first (never
commit real Factiva HTML or article text).

### A direct source shows AUTH_REQUIRED
Expected when a session expires. Run
`uv run python -m app.cli auth-init --source <name>`, sign in (Duo included),
close the browser. See [authentication.md](authentication.md).

### A source shows SOURCE_LAYOUT_CHANGED / "No articles discovered"
The publisher moved its RSS feeds. Check the URLs in
`app/collectors/<source>.py::rss_feeds` in a normal browser and update them.
See [source-adapters.md](source-adapters.md).

### RATE_LIMITED
The app backs off automatically next run. If persistent, raise
`PER_SOURCE_DELAY_SECONDS` in `.env` and lower `MAX_ARTICLES_PER_SOURCE`.

### CLAUDE_AUTH_REQUIRED
Claude Code's session expired. Open a terminal, run `claude`, complete the
official sign-in, then `uv run python -m app.cli run-daily --resume`.

### CLAUDE_USAGE_LIMIT_REACHED
Your Claude subscription hit its usage limit mid-run. Completed work is cached;
if enough summaries existed you got a clearly labeled degraded brief. After the
limit resets, run `uv run python -m app.cli run-daily --resume` — only the
missing pieces are generated.

### CLAUDE_NOT_INSTALLED / CLAUDE_CAPABILITY_UNSUPPORTED
Install or update Claude Code: `npm install -g @anthropic-ai/claude-code` or
`claude update`. The app refuses to run summarization if the installed CLI
cannot disable agent tools — that is deliberate.

### Brief says "Degraded brief" at the top
Claude became unavailable partway through (see the two entries above). The
degraded brief only contains deterministic digests of validated summaries with
full citations — rerun with `--resume` once Claude is available to regenerate
a full brief for the same day.

### LLM_PROVIDER_FAILED / INVALID_LLM_OUTPUT
Check the API key (`doctor`), your provider status page, and the model name
(`ANTHROPIC_MODEL` / `OPENAI_MODEL` in `.env`). Structured-output failures are
retried 3 times per call; occasional single-article failures are tolerated and
the affected article is simply omitted from the brief.

### Brief is DRAFT_REVIEW_REQUIRED
Citation validation found a problem (listed on the brief page under
`validation_notes` and in Runs → events). The brief file still exists for
manual review; fix the underlying issue and rerun
`uv run python -m app.cli generate-brief`.

### Playwright "Executable doesn't exist"
`uv run python -m playwright install chromium`.

### The dashboard shows nothing
The database is empty until the first run. Use the "Run synthetic demo" button
or `run-daily --synthetic` to verify the installation offline.

### Empty/short brief
Fewer clusters → shorter brief; the composer expands depth automatically but
never pads with filler. Check the Runs page for per-source failures.

### Where are the logs?
`logs/dimon_brief.jsonl` (rotating, secrets redacted). The dashboard Runs page
shows per-run safe events.
