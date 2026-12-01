# Dimon Brief

**A local-first daily news brief that reads five papers so you don't have to — and refuses to publish when it can't stand behind what it wrote.** Every morning Dimon Brief collects the day's stories from the Wall Street Journal, New York Times, Washington Post, Financial Times and New York Post, deduplicates and clusters coverage of the same event, ranks the clusters with transparent weights, compares how each paper frames them, and writes one brief with every claim linked to its source. Most of the code is not the writing — it is the machinery that checks the writing: dated-figure rules, causal-hedging rules, number and quotation grounding against the exact material the writer saw, a bounded review-and-correct loop, deterministic citation validation, and source-health gates that hold a brief as a draft instead of silently shipping a four-paper brief as a five-paper one. It runs on your own machine, with nothing but public RSS feeds by default.

> Not affiliated with Jamie Dimon or JPMorgan Chase — the name is an homage to the famously voracious morning reading habit, nothing more.

## Two modes

| | **RSS mode** (default) | **Factiva mode** |
|---|---|---|
| What it is | A **demo / light brief** built from the publications' **public RSS feeds**: headline, link, timestamp and the feed's short abstract | A **full-text brief** read through Factiva (WSJ, NYT, WaPo, FT) plus New York Post's feed |
| Credentials | **None** | **Requires access to Factiva through your own institution** (e.g., a university library) **and compliance with its license terms** |
| Article text | Feed abstracts only (≈15–30 words each); no article page is ever requested | Full article text, held temporarily and purged on a schedule |
| Typical length | ~900–1,800 words | ~3,000–3,800 words |
| Select with | `COLLECTOR=rss` | `COLLECTOR=factiva` |

Independently of the collector, choose who writes the brief:

| `LLM_PROVIDER` | Needs | Output |
|---|---|---|
| `offline` (default) | Nothing | Extractive digest: clustered, ranked headlines and abstracts. No AI synthesis, no reviewer — but the same clustering, ranking, validation and source-health gates. |
| `claude_cli` | [Claude Code](https://docs.anthropic.com/en/docs/claude-code) installed and signed in (`claude`) | Full synthesis, framing comparison, review loop, single narrative article. Uses your Claude subscription; no API key. |
| `anthropic` / `openai` | An API key and `ENABLE_API_PROVIDERS=true` | Same as `claude_cli`, metered. Never used as a silent fallback. |

## Quickstart (RSS mode — no credentials, a few minutes)

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/) (`pipx install uv`, `brew install uv`, or `winget install astral-sh.uv`; uv fetches Python for you).

```bash
git clone https://github.com/<you>/dimon-brief.git
cd dimon-brief
uv sync                                  # pinned dependencies from uv.lock
uv run python -m app.cli setup           # creates data/ and the local SQLite DB
uv run python -m app.cli run-daily       # collect public feeds → brief
```

The brief lands in `data/briefs/dimon-brief-YYYY-MM-DD.md` (and `.html`). Browse it, the run history and source health in the local dashboard:

```bash
uv run python -m app.cli serve           # http://127.0.0.1:8770
```

No `.env` is needed for this. To customize anything, `cp .env.example .env` (Windows: `copy .env.example .env`); every variable is documented there.

**Prefer pip?** `python -m venv .venv`, activate it, then `pip install -r requirements.txt` (pinned) and run the same `python -m app.cli …` commands.

### Upgrade the RSS brief with Claude

```bash
npm install -g @anthropic-ai/claude-code
claude                                    # complete the official sign-in once, then exit
# in .env:  LLM_PROVIDER=claude_cli
uv run python -m app.cli doctor           # verifies the CLI, its flags and the login
uv run python -m app.cli run-daily
```

The writer and reviewer are told when the corpus is abstract-only, and the length targets shrink accordingly (`RSS_BRIEF_TARGET_*`), so a thin corpus produces a shorter honest brief rather than a padded one. The brief's header says which mode produced it.

See [examples/sample-brief.md](examples/sample-brief.md) for a full Factiva-mode brief (sanitized: headlines and the brief's own synthesis only).

## Architecture

```
collection ─► clustering ─► ranking ─► synthesis ─► multi-layer review ─► deterministic validation ─► source-health gating ─► publish | draft
```

| Stage | What happens | Where |
|---|---|---|
| **Collection** | One collector per publication behind a common interface (`check_authentication` / `discover_articles` / `retrieve_article`). RSS: feed metadata only. Factiva: one shared authenticated session feeding four publication views, with metadata-only LLM triage *before* any full text is opened. One source failing never stops the run. | `app/collectors/` |
| **Clustering** | Exact dedup, then a hybrid similarity (lexical cosine + entity overlap within a time window) — no embeddings, fully deterministic. | `app/clustering/` |
| **Ranking** | Transparent weighted signals (cross-source coverage, placement, recency, economic/policy/systemic significance, opinion and off-topic penalties), weights in config; a per-source representation floor. | `app/ranking/` |
| **Synthesis** | Batched per-article summaries → per-cluster cross-paper synthesis (agreement, emphasis and framing differences) → one narrative article or a deterministic digest. Per-item caching; the model is part of the cache key. | `app/summarization/`, `app/briefing/` |
| **Multi-layer review** | (1) *Synthesis fidelity*: every figure and 3+-word quotation in a synthesis must appear in a member article; unsupported unique facts are removed, prose is flagged. (2) *Grounding*: every figure and quotation in the written brief must be found in exactly what the writer was given. (3) *Editorial review loop*: an independent reviewer sees all writer inputs, returns structured findings, and a bounded review → correct → re-review loop runs; the reviewer must confirm every covered story or the brief is a draft. | `app/quality/`, `app/briefing/grounding.py`, `app/briefing/review.py` |
| **Deterministic validation** | Every link must point to an article actually collected (never a login page, signed URL or test fixture); every covered story needs a supporting citation; every covered source must be cited; a failed source can never be claimed as coverage and must be disclosed in a Source Health section that matches the machine-generated lines; reviewer annotations may not leak into copy. Any failure gates publishing. | `app/briefing/validator.py` |
| **Source-health gating** | See below. Failures are disclosed in the brief's Source Health section, never hidden. | `app/pipeline.py` |

### Reliability engineering

- **Time-fidelity rules.** Figures from live situations carry their as-of time when the material gives one; untimed market figures are never relabeled as closes or settlements; vague times are never sharpened ("last week" never becomes "Friday"); events older than the edition are dated and never framed as today's news. Rolling feeds and print editions get different staleness rules.
- **Causal hedging.** A causal claim stated as reported fact must come from the material and be attributed to the paper that made it. The brief's own analysis may argue causality only when framed as analysis, grounded in cited facts, and hedged in proportion to the evidence. The reviewer checks the same standard the writer is held to.
- **Three-tier source health with hard blocks.** Per source, on the same-day corpus: below `PUBLISH_MIN_ARTICLES_PER_SOURCE − 1` **blocks**; exactly one short publishes only as **DEGRADED** and only if ingestion diagnostics verifiably resolved (an undiagnosable shortfall blocks); at or above the floor is eligible for **OK**. Hard blocks on top: too few delivering sources (`PUBLISH_MIN_SOURCES`), or a healthy source with a real corpus that ended up with zero covered stories. A blocked brief is written as `DRAFT_REVIEW_REQUIRED`, not published.
- **Graceful degradation.** If the LLM becomes unavailable mid-run (usage limit, expired login), a clearly disclosed degraded brief is built from validated cached work; `run-daily --resume` finishes later without repeating completed calls. A failed narrative falls back to the deterministic digest.
- **Test suite.** 1,158 tests (unit, integration, security) run hermetically — no network logins, no credentials, no LLM — on every push via GitHub Actions on Linux and Windows.

## Factiva setup (full-text mode)

You need Factiva access through **your own institution** and must follow its license terms. The collector drives a normal, visible-on-first-use browser session; it never bypasses CAPTCHAs, MFA or access-denied pages — it reports them and stops that source.

1. `uv run python -m playwright install chromium`
2. In `.env`: `COLLECTOR=factiva`, and set `FACTIVA_ENTRY_URL`, `FACTIVA_START_URL` and `FACTIVA_SEARCH_URL` to your library's Factiva entry link and proxied Factiva hosts (`.env.example` shows the shape).
3. Sign in once, interactively: `uv run python -m app.cli auth-init` — a browser opens; complete your institution's SSO and any MFA yourself, confirm Factiva loads, close the window. The session is kept in `data/browser-profile/` (git-ignored; never share it).
4. Optional, for unattended re-login when the session expires: `uv run python -m app.cli auth-store` saves your institutional username/password to the **OS keyring** (hidden prompt). Credentials are never stored in `.env`, logs or LLM prompts. MFA is never automated — an MFA challenge stops the Factiva source, the run continues with New York Post, and the brief discloses the gap.
5. Verify without collecting article text: `uv run python -m app.cli run-source factiva --dry-run`, then a small real pull: `run-source factiva --limit 2`.

The reference deployment is a university library behind EZproxy; SSO page detection in `app/collectors/factiva_parser.py` and `app/auth/` reflects that setup, so another institution's sign-in flow may need small adaptations there. Details: [docs/factiva-collector.md](docs/factiva-collector.md), [docs/authentication.md](docs/authentication.md).

## Scheduling

**Windows (Task Scheduler):**

```powershell
.\scripts\install_task_scheduler.ps1             # daily at 05:45 local
.\scripts\install_task_scheduler.ps1 -At "06:30" # custom time
Get-ScheduledTask -TaskName "DimonBrief-Daily"   # verify
Unregister-ScheduledTask -TaskName "DimonBrief-Daily" -Confirm:$false   # remove
```

`scripts\install_schedule.ps1` installs a fuller production set (daily run, catch-up at logon, watchdog, weekly audit). Run tasks as your own user: the Claude CLI login and the Factiva browser profile belong to your profile. See [docs/scheduling-windows.md](docs/scheduling-windows.md).

**macOS / Linux (cron or systemd):** `scripts/run_daily.sh` is the equivalent entry point, e.g. `45 5 * * * /path/to/dimon-brief/scripts/run_daily.sh`. See [docs/scheduling-macos-linux.md](docs/scheduling-macos-linux.md).

**Any OS:** `uv run python -m app.cli serve` also runs an in-process scheduler at `DAILY_RUN_TIME` while the dashboard is up. An overlap lock prevents concurrent runs.

## Commands

| Command | Purpose |
|---|---|
| `python -m app.cli setup` | Create data directories, initialize the database |
| `python -m app.cli doctor` | Environment, provider and (Factiva mode) session health check |
| `python -m app.cli run-daily [--resume]` | Full pipeline once; `--resume` reuses today's completed work |
| `python -m app.cli run-daily --synthetic` | Offline demo on synthetic fixtures (no network) |
| `python -m app.cli run-source <name>` | One source only (`wsj`, `ny_post`, … or `factiva`) |
| `python -m app.cli generate-brief` | Rebuild today's brief from already-collected articles |
| `python -m app.cli auth-init` / `auth-store` / `auth-clear` | Factiva sign-in / save / remove keyring credentials |
| `python -m app.cli purge-expired` | Delete expired temporary article text |
| `python -m app.cli serve` | Dashboard + scheduler at http://127.0.0.1:8770 |

(Prefix with `uv run` when using uv.)

## Development

```bash
uv sync
uv run pytest                 # full suite
uv run ruff check . && uv run ruff format --check .
uv run mypy app
uv run pre-commit run --all-files   # includes detect-secrets
```

Fixtures are synthetic; never commit real article text, run reports, briefs, `.env`, or anything under `data/`. More in [docs/development.md](docs/development.md) and [docs/architecture.md](docs/architecture.md).

## Privacy and data

Everything runs locally. Generated briefs, run reports, the database, cached LLM output and the browser profile live under `data/` (git-ignored). Full article text (Factiva mode) is temporary and purged after `TEMP_ARTICLE_RETENTION_HOURS`. With `claude_cli`, article text goes to Claude through the CLI over stdin; cookies, credentials and headers are never sent to any model. See [docs/security.md](docs/security.md) and [docs/publisher-compliance.md](docs/publisher-compliance.md).

## Access & compliance

**Access & compliance:** This tool can automate collection from sources governed by your institution's database license agreements (e.g., Factiva via university libraries) and publishers' terms of service. You are responsible for ensuring your use complies with those agreements. The authors do not grant or imply any right of access to licensed content. Keep collection volumes modest; this project is intended for personal, non-commercial research use.

## License

[MIT](LICENSE). Publication names are used only to identify sources; this project is not affiliated with or endorsed by any publisher, Dow Jones/Factiva, or Jamie Dimon.
