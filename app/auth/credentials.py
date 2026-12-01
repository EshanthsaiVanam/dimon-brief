"""UT credential storage — OS keyring only.

The user's UT EID and password live in the operating system's credential
vault (Windows Credential Manager via ``keyring``), entered once through a
hidden local prompt. They are never written to ``.env`` or any file, never
logged, never placed in argv, and never included in an LLM payload. The
password is read at exactly one place: the browser driver, at the moment it
fills the UT SSO form (policy amended 2026-07-28 at the user's direction).

Duo remains entirely manual: nothing here stores or automates a second
factor.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

_SERVICE = "dimon-brief-ut-sso"
_EID_KEY = "ut-eid"


def store_ut_credentials(eid: str, password: str) -> None:
    """Save the UT EID and password to the OS keyring."""
    import keyring

    eid = (eid or "").strip()
    if not eid or not password:
        raise ValueError("both an EID and a password are required")
    keyring.set_password(_SERVICE, _EID_KEY, eid)
    keyring.set_password(_SERVICE, eid, password)
    logger.info("UT credentials stored in the OS keyring (service %s)", _SERVICE)


def load_ut_credentials() -> tuple[str, str] | None:
    """(eid, password) from the OS keyring, or None when not stored."""
    import keyring

    try:
        eid = keyring.get_password(_SERVICE, _EID_KEY)
        if not eid:
            return None
        password = keyring.get_password(_SERVICE, eid)
    except Exception as exc:
        logger.warning("OS keyring unavailable (%s)", type(exc).__name__)
        return None
    if not password:
        return None
    return eid, password


def clear_ut_credentials() -> bool:
    """Remove stored credentials. Returns True when something was deleted."""
    import keyring

    removed = False
    try:
        eid = keyring.get_password(_SERVICE, _EID_KEY)
        if eid:
            try:
                keyring.delete_password(_SERVICE, eid)
                removed = True
            except keyring.errors.PasswordDeleteError:
                pass
        try:
            keyring.delete_password(_SERVICE, _EID_KEY)
            removed = True
        except keyring.errors.PasswordDeleteError:
            pass
    except Exception as exc:
        logger.warning("OS keyring unavailable (%s)", type(exc).__name__)
    return removed
