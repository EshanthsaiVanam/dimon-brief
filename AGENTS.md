# AGENTS.md — Rules for coding agents (Claude Code, Codex, and others)

This is a personal, local-first news-briefing application. It touches authenticated
browser sessions and LLM API keys. The following rules are **hard constraints**.

## Security rules (never violate)

1. **Never read `.env`** or any `.env.*` file except `.env.example`.
2. **Never read** `data/browser-profile/`, `data/auth/`, `data/temp/`, `logs/`,
   `*.db`/`*.sqlite*` files, cookie stores, session storage, or credential files.
3. **Never print, log, echo, or commit secrets** — API keys, passwords, cookies,
   session tokens, authorization headers.
4. **Never weaken `.gitignore`** or `.claude/settings.json` deny rules.
5. **Never disable or bypass secret scanning / pre-commit hooks** to make a check pass.
6. **Never use "dangerously skip permissions" modes.**
7. **Never bypass access controls** — no paywall bypass, CAPTCHA solving, MFA/Duo
   automation, proxy rotation, identity spoofing, or stealth browser plugins.
8. **Never commit real publisher article text.** Tests use synthetic fixtures only.
9. **Never commit personal credentials** or the user's browser profile.
10. **Never send cookies, headers, HTML storage, or credentials to an LLM.** Only
    extracted article text and necessary metadata go into prompts.
11. **Claude Code CLI runtime rules** (the production LLM provider runs on the
    user's Claude subscription via the local `claude` executable):
    - Never read, copy, export, or log Claude authentication data or credential
      storage. The official CLI manages its own auth; the only status source is
      `claude auth status`, retained sanitized (logged_in + subscription type).
    - Never automate claude.ai with a browser, and never use browser cookies as
      Claude authentication.
    - Never read `data/temp/claude-runtime/` or `data/claude-runtime/` — these
      hold runtime prompt workspaces.
    - Never pass article content through command-line arguments (stdin only),
      and never let a runtime Claude invocation run with tools enabled or with
      the repository as its working directory.
    - Never re-enable a paid API fallback path; `ENABLE_API_PROVIDERS=false`
      is the default and there is no automatic fallback by design.
    - Never add Claude username/password/token/cookie variables to `.env`.
12. **Factiva ingestion rules** (`COLLECTOR=factiva`: WSJ, NYT, Washington Post and Financial Times
    through the user's own institutional Factiva access):
    - Institutional credentials live ONLY in the OS keyring (Windows Credential
      Manager), entered by the user through a hidden local prompt
      (`auth-store`). Never in `.env`, argv, logs, code, the repository, or
      any LLM payload; the stored password is read only inside the browser
      driver at the moment the institution's SSO form is filled.
    - Never store, log, or transmit Duo codes, and never automate Duo. The
      SSO password form may be auto-filled from the keyring; any interactive
      Duo challenge beyond the user's own trusted-device window stops the
      source with AUTH_REQUIRED.
    - Never bypass a Factiva CAPTCHA, access-denied, or login page — the one
      permitted interaction with a login page is filling the user's own
      keyring credentials into the institution's SSO form; everything else is detect,
      report (`AUTH_REQUIRED` / `ACCESS_DENIED`), and stop that source.
    - Never add stealth automation, proxy rotation, or user-agent spoofing to
      the Factiva driver.
    - Never re-enable direct NYTimes.com collection by default; it blocked
      automated sign-in and `ENABLE_DIRECT_NYT=false` is deliberate.
    - Never commit real Factiva HTML or publisher article text — the fixtures
      in `tests/fixtures/factiva_pages.py` are synthetic and must stay so.
    - Never let a Factiva failure break the New York Post adapter.
13. **RSS mode is the default and must stay credential-free.** The RSS
    collector reads public feeds only: it never requests article pages, never
    needs a login, and stores no more than the bounded feed abstract
    (`MAX_ABSTRACT_WORDS`). The `offline` provider must never call a network
    service or invent text: it is extractive by contract.
    - Send only listing metadata (headlines, sections, dates) to the selection
      stage — article bodies are retrieved after selection, not before.

## Engineering rules

- Run `uv run pytest` after meaningful changes; keep the suite green.
- Run `uv run ruff check .` and `uv run mypy app` before declaring work done.
- Keep source adapters modular — one file per publication in `app/collectors/`,
  conforming to the `SourceCollector` protocol in `app/collectors/base.py`.
- Prefer reversible Alembic migrations.
- Use synthetic fixtures in `tests/fixtures/` for source-layout tests.
- Document assumptions in `docs/decisions/`.
- Do not make destructive changes outside this repository.
- A failure in one source adapter must never abort the whole daily run.
- Full article text is temporary data: it lives only in `TemporaryArticleContent`
  / `data/temp/` and is purged after the configured retention period.

## Verification labels for source adapters

Adapters must carry one of: `VERIFIED`, `PARTIALLY_VERIFIED`,
`UNVERIFIED_PENDING_USER_AUTH`. Never claim an adapter works against a live
publication unless it was actually exercised with an authorized session.
