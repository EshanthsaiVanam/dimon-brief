"""Browser session persistence for the Factiva/EZproxy login.

UT's Shibboleth IdP and EZproxy both issue **session cookies** (no expiry).
Chromium keeps those in memory and drops them when the browser closes, so a
persistent profile alone does not carry the login from ``auth-init`` into the
next process — the following run gets bounced to the SSO endpoint.

Playwright's ``storage_state`` serializes cookies *including* session cookies,
so we save it after a successful sign-in and seed it back before collecting.

Security: the state file lives in ``data/auth/`` (git-ignored and
agent-read-denied, like the browser profile), is written with owner-only
permissions where the OS supports it, and its contents are never logged —
only counts and hostnames.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

from app.config import Settings

logger = logging.getLogger(__name__)

STATE_FILENAME = "factiva_state.json"

# Only cookies for these domains are persisted. The browser profile picks up
# hundreds of unrelated (mostly advertising) cookies; storing them would put
# far more data at rest than the login actually needs.
RELEVANT_COOKIE_DOMAINS = (
    "utexas.edu",
    "ezproxy.lib.utexas.edu",
    "factiva.com",
    "dowjones.com",
    "dj.com",
    "duosecurity.com",
    "shibboleth",
)


def is_relevant_cookie(cookie: dict[str, Any]) -> bool:
    domain = str(cookie.get("domain", "")).lower().lstrip(".")
    return any(marker in domain for marker in RELEVANT_COOKIE_DOMAINS)


def filter_cookies(cookies: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the UT/Factiva login cookies."""
    return [c for c in cookies if is_relevant_cookie(c)]


def state_path(settings: Settings) -> Path:
    return settings.resolve(settings.auth_dir) / STATE_FILENAME


def _restrict_permissions(path: Path) -> None:
    """Owner-only access where the platform supports it."""
    with contextlib.suppress(OSError, NotImplementedError):
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


async def save_state(context: Any, settings: Settings) -> Path | None:
    """Persist the UT/Factiva login cookies after a successful sign-in.

    Playwright's storage_state includes every cookie in the profile; we narrow
    it to the domains the login actually needs before writing.
    """
    path = state_path(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        state = await context.storage_state()
    except Exception as exc:
        logger.warning("could not read browser session state: %s", type(exc).__name__)
        return None

    cookies = state.get("cookies", []) if isinstance(state, dict) else []
    relevant = filter_cookies([c for c in cookies if isinstance(c, dict)])
    if not relevant:
        logger.info("no UT/Factiva cookies present yet; nothing saved")
        return None
    try:
        path.write_text(
            json.dumps({"cookies": relevant, "origins": []}, ensure_ascii=False),
            encoding="utf-8",
        )
    except OSError as exc:
        logger.warning("could not write browser session state: %s", type(exc).__name__)
        return None
    _restrict_permissions(path)
    logger.info("saved browser session state (%s)", summarize_cookies(relevant))
    return path


def load_cookies(settings: Settings) -> list[dict[str, Any]]:
    """Cookies from the saved state, or [] when absent/unreadable.

    Values are never logged; only the parsed structure is returned to the
    browser context.
    """
    path = state_path(settings)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("saved browser session state is unreadable; ignoring it")
        return []
    cookies = data.get("cookies") if isinstance(data, dict) else None
    if not isinstance(cookies, list):
        return []
    valid = [
        cookie
        for cookie in cookies
        if isinstance(cookie, dict) and cookie.get("name") and cookie.get("domain")
    ]
    # Also filter on read, so a state file written before scoping existed
    # cannot re-seed hundreds of unrelated cookies.
    return filter_cookies(valid)


def summarize_cookies(cookies: list[dict[str, Any]]) -> str:
    """Safe one-line description: counts and hosts only, never values."""
    if not cookies:
        return "no saved cookies"
    hosts = sorted({str(c.get("domain", "")).lstrip(".") for c in cookies if c.get("domain")})
    shown = ", ".join(hosts[:4]) + (" …" if len(hosts) > 4 else "")
    return f"{len(cookies)} cookies for {len(hosts)} host(s): {shown}"


async def seed_context(context: Any, settings: Settings) -> int:
    """Restore saved cookies into a browser context. Returns how many."""
    cookies = load_cookies(settings)
    if not cookies:
        return 0
    try:
        await context.add_cookies(cookies)
    except Exception as exc:
        logger.warning("could not restore saved cookies: %s", type(exc).__name__)
        return 0
    logger.info("restored browser session state (%s)", summarize_cookies(cookies))
    return len(cookies)


def clear_state(settings: Settings) -> bool:
    path = state_path(settings)
    if path.exists():
        with contextlib.suppress(OSError):
            path.unlink()
            return True
    return False
