# Authentication

Two independent authentication domains exist and are never mixed:

1. **Publisher access** — the persistent Playwright browser profile below.
   In the default `factiva_primary` mode this means exactly two sign-ins:
   **Factiva via UT Austin** (covering WSJ, NYT, Washington Post, and FT) and
   **New York Post**. See [factiva-collector.md](factiva-collector.md).
2. **Claude access** — managed entirely by the official Claude Code CLI
   (`claude` sign-in). This app never reads Claude credential storage, never
   automates claude.ai, and never uses browser cookies as Claude auth. See
   [claude-cli-provider.md](claude-cli-provider.md). If Claude auth expires,
   runs report `CLAUDE_AUTH_REQUIRED`; run `claude` and sign in again.

## Design (publisher access)

The **only supported authentication mechanism** is a persistent local Playwright
browser profile at `data/browser-profile/` (git-ignored, agent-read-denied).

```
uv run python -m app.cli auth-init                    # Factiva (UT) + New York Post
uv run python -m app.cli auth-init --source factiva   # Factiva only
uv run python -m app.cli auth-init --source ny_post   # New York Post only
```

opens a **visible** Chromium window using that profile. For Factiva it opens
the UT Libraries database page (`FACTIVA_ENTRY_URL`,
`guides.lib.utexas.edu/db/144`), clicks the Factiva access link by its visible
text, and waits while you complete UT SSO and **Duo, which is never
automated**; it confirms the browser reached Factiva through
`ezproxy.lib.utexas.edu` and opens the Factiva home
(`FACTIVA_START_URL`, `/Pages/Index`). Then you close the window. Sessions persist in the profile and scheduled runs reuse
them headlessly (`HEADLESS_AFTER_INITIAL_AUTH=true`).

Your UT EID, UT password, and Duo codes are never stored, read, logged, or
transmitted by this application, and no Factiva credential variables exist in
`.env`.

Nothing about this flow stores, reads, or transmits your passwords. The app
never fills login forms, never answers MFA prompts, never solves CAPTCHAs.

## Session expiration — Factiva

A Factiva session expiry affects **all four Factiva-backed publications at
once** (WSJ, NYT, Washington Post, FT). The run marks them `AUTH_REQUIRED`,
continues with New York Post, and the brief discloses the four missing
titles. Fix it with:

```
uv run python -m app.cli auth-init --source factiva
uv run python -m app.cli run-daily --resume
```

Blocking pages (CAPTCHA, "unusual traffic", access denied) stop Factiva
immediately with `ACCESS_DENIED` and no retry — sign in manually in a normal
browser and confirm the account is in good standing before rerunning.

## Session expiration — direct adapters

When a direct publisher session expires the collector:

1. Detects the auth wall (login redirect, paywall marker, HTTP 401/403) —
   after at most 3 failed article retrievals it stops contacting that source.
2. Marks the source `AUTH_REQUIRED` in the database.
3. Continues processing the remaining sources.
4. Produces a clear notification in the CLI output, the dashboard, the brief's
   Source Health section, and (if enabled) email:

   ```
   Wall Street Journal requires reauthentication.
   Run: python -m app.cli auth-init --source wsj
   The remaining four sources were processed normally.
   ```

Reauthentication = rerun `auth-init` (optionally `--source X`), sign in, close
the window. There is no password guessing and no MFA bypassing, ever.

## Duo specifics

Duo prompts appear during UT sign-in inside the visible browser. Approve them
on your device as usual. If Duo requires re-approval later, the affected source
simply goes `AUTH_REQUIRED` until you rerun `auth-init` — the scheduled headless
run cannot and will not interact with Duo.

## Optional env-password fallback (disabled by default)

`.env` supports `UT_EID` / `UT_PASSWORD` with `ALLOW_ENV_PASSWORD_LOGIN=false`
by default. This exists only for sources whose normal login flow explicitly
permits scripted login, and is **not implemented for any current source** —
the browser profile is the supported path. Never enable it for SSO/Duo flows.

## Where session data lives — and where it must never go

- `data/browser-profile/` — cookies, local storage, everything. Local only.
- Excluded from git (`.gitignore`), from coding agents (`.claude/settings.json`
  deny rules, `AGENTS.md`), from logs (redaction filter), and from LLM payloads
  (pre-send redaction check).
- Do not sync this directory to cloud storage.
