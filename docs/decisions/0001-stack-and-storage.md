# ADR 0001 — Stack and storage

**Status:** accepted (2026-07-27)

## Decisions

1. **uv-managed Python 3.12 venv.** Reproducible on Windows without touching
   the system Anaconda install; `uv sync` restores everything from `uv.lock`.
2. **SQLite + SQLAlchemy 2 + Alembic.** Single-user local tool; SQLite is
   zero-ops, transactional, and file-backupable. `DATABASE_URL` allows moving
   to Postgres without code changes. Alembic manages upgrades from day one.
3. **FastAPI + Jinja + plain HTML forms** for the dashboard. No JS build chain,
   no CDN dependencies (local-first), print-friendly brief rendering.
4. **APScheduler in-process + Windows Task Scheduler scripts.** Either path
   works alone; a filesystem O_EXCL lock arbitrates overlap between them.
