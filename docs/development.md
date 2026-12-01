# Development

## Setup

```powershell
uv sync                        # deps incl. dev group
uv run pre-commit install      # hooks: ruff, detect-secrets, private-key scan
```

## Workflow

1. Read `AGENTS.md` (hard security rules) and `docs/architecture.md`.
2. Write/adjust tests first where practical (`tests/unit`, `tests/integration`,
   `tests/security`). Source-layout tests use synthetic fixtures only.
3. `uv run pytest` — keep 100% pass; core-logic coverage target ≥ 80%
   (`uv run pytest --cov=app`).
4. `uv run ruff check .` and `uv run mypy app` must be clean.
5. Commit with conventional-commit messages (`feat:`, `fix:`, `test:`, ...).
   Pre-commit runs the secret scanners; never bypass them.

## Database changes

Edit `app/database/models.py`, then:

```powershell
uv run alembic revision --autogenerate -m "describe change"
uv run alembic upgrade head
```

Prefer reversible migrations; check the generated `downgrade()`.

## Prompt changes

Any material change to a template in `app/summarization/prompts.py` must bump
the corresponding `*_VERSION` string — the LLM cache is keyed on it.

### Replay before shipping; audit weekly

- `uv run python -m app.cli replay-briefs [--days 5] [--mock]` re-runs the
  CURRENT writer + review loop over the last N stored days' story material
  and compares each day's quality scorecard before → after (words, stories,
  citations per paper, review rounds, ungrounded specifics, published). It is
  read-only: no LLM cache, no Briefing rows, brief files, run reports,
  scorecard history or email — only `data/reports/replay-<timestamp>.md`.
  Real runs cost live Claude calls; `--mock` is a free dry run. The report
  lists its approximations (stored covered clusters, cached summaries,
  run-window source counts, roundup re-spliced, corpus gates not re-run).
- `uv run python -m app.cli audit-brief [--latest | --date YYYY-MM-DD]` is an
  independent check with its own prompt (`app/quality/audit.py`, never the
  editorial reviewer's): one call on the strongest configured model scores
  accuracy, attribution and balance (1-5) with quoted problems, saves
  `data/reports/audit-<date>.md`, and emails a summary only when email is
  enabled. `scripts/install_schedule.ps1` registers it as `DimonBrief-Audit`
  (Sundays 9:00, log `logs\audit.log`).

## Ranking changes

Weights live in `app/config.py::DEFAULT_RANKING_WEIGHTS` and are overridable
via settings. Signals must stay inspectable: every component is stored on the
cluster row (`signals_json`).

## Claude CLI provider development

- Automated tests must NEVER invoke the real `claude` binary — they use the
  fake CLI (`tests/fixtures/fake_claude.py` + the `fake_claude` conftest
  fixture), which simulates capability sets (`FAKE_CLAUDE_CAPS`) and failure
  modes (`FAKE_CLAUDE_MODE`: auth_error, usage_limit, timeout, malformed_json,
  partial_batch, secret_stderr, review_reject, ...).
- Batched prompt or schema changes must bump `BATCH_*_VERSION` /
  `EDITORIAL_*_VERSION` in `app/summarization/prompts.py` (cache keys).
- Never add argv-transported complex strings to the provider: npm's `.cmd`
  shim mangles quotes/newlines through cmd.exe — prompts and schemas go via
  stdin on shim transports (see `_argv_safe` in `app/llm/claude_cli.py`).
- One manual live smoke test exists (see docs/claude-cli-provider.md); do not
  wire it into CI or pytest.

## Testing conventions

- `app_settings` fixture (tests/conftest.py) gives an isolated temp DB + dirs.
- Collectors are tested with `FakeFetcher` + synthetic HTML/RSS fixtures.
- The `MockProvider` is deterministic and derives output only from the prompt —
  use it for all pipeline tests.
- Never commit real publisher article text or real credentials, even in
  fixtures.
