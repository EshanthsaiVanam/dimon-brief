# Security

## Threat model

Personal, local-only tool. Protected assets: publisher credentials/sessions,
LLM API keys, and (transiently) article text the user is licensed to read.

## Controls

| Control | Implementation |
|---|---|
| Secrets never committed | `.gitignore` (`.env`, profiles, DBs, logs, briefs); detect-secrets + detect-private-key in pre-commit; security tests assert `git check-ignore` |
| Secrets never read by agents | `.claude/settings.json` deny rules; `AGENTS.md`/`CLAUDE.md` hard rules |
| Secrets never logged | `SecretStr` fields; `RedactionFilter` on every log handler (exact-match on registered values + pattern match on keys/tokens/cookies/private keys); `safe_error_message()` for exceptions |
| Secrets never sent to LLMs | `complete_structured` refuses any prompt containing a registered secret or secret-shaped pattern (`PayloadRejectedError`); prompts receive only extracted text + metadata |
| Dashboard never shows secrets | Settings page renders "configured"/"not set" only; tested |
| No access-control bypass | Collectors *detect* paywalls/challenges/rate limits and convert them to safe statuses; no stealth plugins, no proxy rotation, no MFA automation |
| Temporary article text | Separate table + `data/temp/`, `expires_at` enforced by `purge-expired` (also runs post-pipeline and hourly under `serve`) |
| UT/Factiva credentials never touched | Sign-in happens in the visible browser only; no UT EID, password, or Duo code is stored, read, logged, or transmitted; no Factiva credential variables exist in `.env`; Duo is never automated; tested by `tests/security/test_factiva_security.py` |
| Factiva blocking pages | CAPTCHA / access-denied / login pages stop that source immediately with no retry and no bypass; no stealth plugins, proxy rotation, or user-agent spoofing anywhere in the Factiva driver (asserted by test) |
| Factiva data hygiene | Run stats hold only counts, dates, section names, and safe errors; selection prompts carry headlines and metadata only (never article bodies); fixtures are synthetic, and no real Factiva HTML or publisher article text is committed |
| Claude auth never touched | Official CLI manages its own login; only `claude auth status` is consulted and the retained result is sanitized to logged_in + subscription type (never email/org/tokens); no claude.ai automation; no Claude credential env vars |
| Claude runtime isolation | Prompts via stdin only (never argv/process listings); each invocation runs in an empty workspace under `data/temp/claude-runtime/` (git-ignored, agent-read-denied), tools disabled, no session persistence, workspace deleted in `finally`, orphans swept; child env strips API keys so no metered billing is possible |
| No paid-API fallback | `ENABLE_API_PROVIDERS=false` default; the factory refuses API providers without explicit opt-in; no automatic fallback path exists |
| Claude stderr hygiene | Failures stored only as redacted, truncated classified summaries; raw stderr never persisted or displayed |
| Local by default | Binds `127.0.0.1`; email delivery opt-in |

## Encryption at rest

Temporary article text is stored unencrypted in the local SQLite database, with
strict ignore rules and scheduled deletion. We deliberately did not invent
custom cryptography (see the project rule against weak home-rolled crypto).
**Recommendation:** enable BitLocker (Windows) or FileVault (macOS) so the
whole data directory is encrypted at rest.

## Security testing

`tests/security/test_secret_safety.py` covers: git-ignore of every sensitive
path class, no tracked secret files, log redaction, exception redaction, LLM
payload rejection (cookies and registered secrets), prompt templates free of
credential placeholders, and dashboard secret hygiene. Run with `uv run pytest tests/security`.

## Incident response

If a secret leaks (committed, logged, or emailed): rotate it immediately at the
provider, purge it from git history if committed, and rerun
`uv run pre-commit run --all-files` to re-scan.
