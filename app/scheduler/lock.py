"""Filesystem lock preventing overlapping daily runs.

Atomic create (O_EXCL) of a lock file containing the PID and start time.
A lock is stale when its owning process is no longer alive (checked via the
OS, not guessed from age) or, as a fallback for unreadable lock files, when
it is older than ``max_age_hours``. The watchdog reads the same lock through
``inspect_run_lock`` to distinguish "still running" from "never started".
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.config import get_settings

logger = logging.getLogger(__name__)

LOCK_NAME = "daily-run.lock"

# Windows process-liveness constants.
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259


class RunLockedError(RuntimeError):
    """Another daily run is already in progress."""


def _lock_path() -> Path:
    settings = get_settings()
    lock_dir = settings.resolve(settings.lock_dir)
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / LOCK_NAME


def pid_alive(pid: int) -> bool:
    """Whether *pid* refers to a live process (never sends a signal)."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


@dataclass
class LockState:
    exists: bool
    pid: int | None = None
    started_at: datetime | None = None
    owner_alive: bool = False

    @property
    def active(self) -> bool:
        return self.exists and self.owner_alive


def inspect_run_lock() -> LockState:
    """Read the lock without touching it (the watchdog's view)."""
    path = _lock_path()
    if not path.exists():
        return LockState(exists=False)
    pid: int | None = None
    started: datetime | None = None
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
        pid = int(info.get("pid", 0)) or None
        started = datetime.fromisoformat(info.get("started_at", ""))
    except Exception:
        pass
    return LockState(
        exists=True,
        pid=pid,
        started_at=started,
        owner_alive=pid_alive(pid) if pid else False,
    )


@contextlib.contextmanager
def acquire_run_lock(max_age_hours: float = 6.0) -> Iterator[None]:
    path = _lock_path()
    if path.exists():
        state = inspect_run_lock()
        if state.active:
            raise RunLockedError(
                f"A daily run is in progress (pid {state.pid}, lock at {path}). "
                "If this is wrong, delete the file and retry."
            )
        if state.pid is not None:
            # Owning process is gone: a crashed or killed run. Safe to break
            # immediately — no age wait (the old 6h age-only rule left the
            # morning run blocked for hours after a kill).
            logger.warning("breaking lock left by dead process %s", state.pid)
        else:
            # Unreadable lock: fall back to the age rule.
            age_hours = max_age_hours + 1.0
            if state.started_at is not None:
                age_hours = (datetime.now(UTC) - state.started_at).total_seconds() / 3600
            if age_hours <= max_age_hours:
                raise RunLockedError(
                    f"An unreadable run lock exists at {path} and is not old enough "
                    "to break automatically. Delete it manually if no run is active."
                )
            logger.warning("breaking stale unreadable run lock (age %.1fh)", age_hours)
        path.unlink(missing_ok=True)

    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        os.write(
            fd,
            json.dumps({"pid": os.getpid(), "started_at": datetime.now(UTC).isoformat()}).encode(),
        )
        os.close(fd)
        yield
    finally:
        path.unlink(missing_ok=True)
