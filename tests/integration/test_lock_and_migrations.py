import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import inspect

from app.scheduler.lock import RunLockedError, _lock_path, acquire_run_lock


class TestRunLock:
    def test_lock_prevents_overlap(self, app_settings):
        with acquire_run_lock(), pytest.raises(RunLockedError), acquire_run_lock():
            pass

    def test_lock_released_after_use(self, app_settings):
        with acquire_run_lock():
            pass
        with acquire_run_lock():
            pass  # no error

    def test_lock_released_on_exception(self, app_settings):
        with pytest.raises(ValueError), acquire_run_lock():
            raise ValueError("boom")
        with acquire_run_lock():
            pass

    def test_stale_lock_broken(self, app_settings):
        path = _lock_path()
        stale = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
        path.write_text(json.dumps({"pid": 0, "started_at": stale}))
        with acquire_run_lock(max_age_hours=6.0):
            pass  # stale lock replaced, no error

    def test_dead_pid_lock_broken_immediately(self, app_settings):
        # A crashed run's lock must not block the morning run for six hours:
        # the owner PID is provably dead, so the lock breaks at once.
        import subprocess
        import sys

        proc = subprocess.Popen([sys.executable, "-c", "pass"])
        proc.wait()
        path = _lock_path()
        path.write_text(json.dumps({"pid": proc.pid, "started_at": datetime.now(UTC).isoformat()}))
        with acquire_run_lock(max_age_hours=6.0):
            pass  # dead-owner lock replaced despite being fresh

    def test_live_pid_lock_refuses(self, app_settings):
        import os

        path = _lock_path()
        path.write_text(
            json.dumps({"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()})
        )
        try:
            with pytest.raises(RunLockedError), acquire_run_lock():
                pass
        finally:
            path.unlink(missing_ok=True)

    def test_inspect_reports_owner_liveness(self, app_settings):
        import os

        from app.scheduler.lock import inspect_run_lock

        assert not inspect_run_lock().exists
        path = _lock_path()
        path.write_text(
            json.dumps({"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()})
        )
        try:
            state = inspect_run_lock()
            assert state.exists and state.owner_alive and state.active
            assert state.pid == os.getpid()
        finally:
            path.unlink(missing_ok=True)


class TestMigrations:
    def test_alembic_migration_creates_all_tables(self, app_settings, tmp_path, monkeypatch):
        from alembic import command
        from alembic.config import Config

        from app.config import PROJECT_ROOT

        cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        db_path = tmp_path / "migrated.db"
        url = f"sqlite:///{db_path.as_posix()}"
        cfg.set_main_option("sqlalchemy.url", url)
        monkeypatch.setenv("DATABASE_URL", url)
        from app.config import get_settings

        get_settings.cache_clear()
        command.upgrade(cfg, "head")

        from sqlalchemy import create_engine

        engine = create_engine(url)
        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        assert {
            "sources",
            "collection_runs",
            "articles",
            "temporary_article_content",
            "article_summaries",
            "story_clusters",
            "cluster_memberships",
            "briefings",
            "run_events",
            "llm_cache",
        } <= tables
        # Claude CLI provider migration columns.
        run_columns = {c["name"] for c in inspector.get_columns("collection_runs")}
        assert {"checkpoint", "llm_metrics_json"} <= run_columns
        engine.dispose()

    def test_claude_migration_upgrade_and_downgrade(self, app_settings, tmp_path, monkeypatch):
        """The new revision applies on top of the previous schema and reverses."""
        from alembic import command
        from alembic.config import Config
        from sqlalchemy import create_engine

        from app.config import PROJECT_ROOT, get_settings

        cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
        db_path = tmp_path / "stepwise.db"
        url = f"sqlite:///{db_path.as_posix()}"
        cfg.set_main_option("sqlalchemy.url", url)
        monkeypatch.setenv("DATABASE_URL", url)
        get_settings.cache_clear()

        # Simulate an existing pre-Claude installation, then upgrade.
        command.upgrade(cfg, "fc6da298d805")  # pragma: allowlist secret
        engine = create_engine(url)
        cols = {c["name"] for c in inspect(engine).get_columns("collection_runs")}
        assert "checkpoint" not in cols
        engine.dispose()

        command.upgrade(cfg, "head")
        engine = create_engine(url)
        cols = {c["name"] for c in inspect(engine).get_columns("collection_runs")}
        assert {"checkpoint", "llm_metrics_json"} <= cols
        engine.dispose()

        # Reversible: downgrade drops only the new columns.
        command.downgrade(cfg, "fc6da298d805")
        engine = create_engine(url)
        cols = {c["name"] for c in inspect(engine).get_columns("collection_runs")}
        assert "checkpoint" not in cols
        assert "status" in cols  # pre-existing data columns intact
        engine.dispose()
