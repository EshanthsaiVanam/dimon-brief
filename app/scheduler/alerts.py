"""Local-first alerts for scheduled-run problems.

A silently skipped morning run is not acceptable: every alert is written to
a dated file under ``data/alerts/`` (the reliable channel), logged at ERROR,
raised as a best-effort Windows toast, and optionally emailed when SMTP
delivery is configured. Failure of any decorative channel never masks the
file + log record.
"""

from __future__ import annotations

import logging
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.config import Settings, get_settings

logger = logging.getLogger(__name__)

_TOAST_TEMPLATE = """
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$xml = @"
<toast><visual><binding template="ToastGeneric"><text>{title}</text><text>{body}</text></binding></visual></toast>
"@
$doc = New-Object Windows.Data.Xml.Dom.XmlDocument
$doc.LoadXml($xml)
$toast = New-Object Windows.UI.Notifications.ToastNotification $doc
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("Dimon Brief").Show($toast)
"""


def _toast(title: str, body: str) -> bool:
    """Best-effort desktop notification; never raises."""
    if sys.platform != "win32":
        return False
    script = _TOAST_TEMPLATE.format(
        title=title.replace('"', "'"), body=body.replace('"', "'")[:180]
    )
    try:
        subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            timeout=20,
            check=False,
        )
        return True
    except Exception:
        return False


def emit_alert(kind: str, title: str, body: str, settings: Settings | None = None) -> Path:
    """Record an alert on every available channel; returns the alert file."""
    settings = settings or get_settings()
    alerts_dir = settings.resolve(settings.alerts_dir)
    alerts_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(ZoneInfo(settings.app_timezone))
    path = alerts_dir / f"alert-{stamp:%Y-%m-%d}-{kind}.txt"
    path.write_text(
        f"{stamp:%Y-%m-%d %H:%M:%S %Z}\nKIND: {kind}\n{title}\n\n{body}\n", encoding="utf-8"
    )
    logger.error("ALERT [%s] %s — %s (recorded at %s)", kind, title, body, path)
    _toast(f"Dimon Brief: {title}", body)
    if settings.enable_email:
        from app.delivery.email import send_email

        send_email(f"Dimon Brief ALERT: {title}", f"<p>{body}</p><p>{kind}</p>", settings)
    return path


def emit_alert_once(
    kind: str, title: str, body: str, settings: Settings | None = None
) -> Path | None:
    """Like :func:`emit_alert`, but at most once per day per ``kind``.

    For conditions a retry or a second trigger would otherwise report again
    (a Duo prompt waiting on the user). Returns None when suppressed.
    """
    settings = settings or get_settings()
    stamp = datetime.now(ZoneInfo(settings.app_timezone))
    existing = settings.resolve(settings.alerts_dir) / f"alert-{stamp:%Y-%m-%d}-{kind}.txt"
    if existing.exists():
        logger.info("alert [%s] already raised today; not repeating it", kind)
        return None
    return emit_alert(kind, title, body, settings)


def record_status(kind: str, message: str, settings: Settings | None = None) -> None:
    """Append a non-alert status line to the day's watchdog log (used for
    'still running' and 'ok' — recorded, never toasted)."""
    settings = settings or get_settings()
    alerts_dir = settings.resolve(settings.alerts_dir)
    alerts_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(ZoneInfo(settings.app_timezone))
    path = alerts_dir / f"watchdog-{stamp:%Y-%m-%d}.log"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"{stamp:%H:%M:%S} [{kind}] {message}\n")
    logger.info("watchdog status [%s]: %s", kind, message)
