"""Telegram delivery, synchronization alerts, and storage alert monitoring."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import platform
import threading
import time
from typing import Any, Callable, Literal
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import __version__
from .database import Database
from .health import is_overdue
from .storage_dashboard import StorageDashboard, storage_thresholds


logger = logging.getLogger("localsync.notifications")

DELIVERY_DELAYS = (0, 15, 60, 300)
CHANGED_ALERT_SECONDS = 3600
MAX_LISTED_FAILURES = 5


class TelegramNotificationError(Exception):
    """A user-facing Telegram delivery error that never includes the bot token."""

    def __init__(self, message: str, *, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


def send_telegram_message(
    bot_token: str,
    chat_id: str,
    text: str,
    *,
    timeout: float = 10,
    opener: Callable[..., Any] = urlopen,
) -> dict[str, Any]:
    token = bot_token.strip()
    target = chat_id.strip()
    if not token or not target:
        raise TelegramNotificationError("A Telegram bot token and chat ID are required.")
    body = json.dumps(
        {"chat_id": target, "text": text[:4096]}, ensure_ascii=False
    ).encode("utf-8")
    request = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"Content-Type": "application/json", "User-Agent": f"LocalSync/{__version__}"},
        method="POST",
    )
    try:
        with opener(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8", errors="replace"))
    except HTTPError as exc:
        description = ""
        try:
            error_payload = json.loads(exc.read().decode("utf-8", errors="replace"))
            description = str(error_payload.get("description") or "")
        except (OSError, ValueError, AttributeError):
            pass
        raise TelegramNotificationError(
            description or f"Telegram rejected the request with HTTP {exc.code}.",
            retryable=exc.code == 429 or exc.code >= 500,
        ) from exc
    except (URLError, OSError, TimeoutError) as exc:
        reason = getattr(exc, "reason", None)
        raise TelegramNotificationError(
            f"Could not connect to Telegram: {reason or type(exc).__name__}.",
            retryable=True,
        ) from exc
    except (ValueError, AttributeError) as exc:
        raise TelegramNotificationError("Telegram returned an unreadable response.") from exc
    if not isinstance(payload, dict) or not payload.get("ok"):
        description = payload.get("description") if isinstance(payload, dict) else None
        raise TelegramNotificationError(str(description or "Telegram did not accept the message."))
    return payload


def _deliver_in_background(telegram: dict[str, Any], text: str) -> None:
    """Send a message without delaying a run, and keep trying while the network is down."""

    def deliver() -> None:
        for position, delay in enumerate(DELIVERY_DELAYS):
            if delay:
                time.sleep(delay)
            try:
                send_telegram_message(telegram["bot_token"], telegram["chat_id"], text)
                return
            except TelegramNotificationError as exc:
                last = position == len(DELIVERY_DELAYS) - 1 or not exc.retryable
                logger.warning(
                    "Telegram did not accept a message%s: %s", "" if last else ", trying again", exc
                )
                if last:
                    return
            except Exception:
                logger.exception("Could not deliver a notification to Telegram")
                return

    threading.Thread(target=deliver, name="localsync-notification", daemon=True).start()


def _usable_telegram(database: Database) -> dict[str, Any] | None:
    try:
        telegram = database.get_telegram_settings(include_token=True)
    except Exception:
        logger.exception("Could not read the Telegram settings")
        return None
    if telegram["enabled"] and telegram.get("bot_token") and telegram.get("chat_id"):
        return telegram
    return None


ALERT_LEVELS = {
    "failed": "failed",
    "partial": "failed",
    "interrupted": "failed",
    "warning": "warning",
    "success": "ok",
    "no_change": "ok",
}


def decide_alert(
    previous: dict[str, Any] | None,
    level: str,
    signature: str,
    now: float,
    repeat_seconds: float,
) -> Literal["alert", "reminder", "recovered", "none"]:
    """Report changes once, repeat an unresolved problem rarely, and announce recovery."""

    known_level = (previous or {}).get("alert_level") or "ok"
    sent_at = (previous or {}).get("alert_sent_at")
    if level == "ok":
        return "recovered" if known_level != "ok" and sent_at else "none"
    if known_level != level or not sent_at:
        return "alert"
    if repeat_seconds and now - sent_at >= repeat_seconds:
        return "reminder"
    if signature != previous.get("alert_signature") and now - sent_at >= CHANGED_ALERT_SECONDS:
        return "alert"
    return "none"


def _format_bytes(size: float) -> str:
    from .executor import format_bytes

    return format_bytes(size)


def _format_duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min {seconds} s" if minutes else f"{seconds} s"


def _format_moment(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%a %d %b, %H:%M")


def _result_lines(summary: dict[str, Any]) -> list[str]:
    removed = summary.get("files_deleted", 0) + summary.get("directories_deleted", 0)
    lines = [
        f"Copied: {summary.get('copies', 0)} file(s), "
        f"{_format_bytes(summary.get('bytes_to_copy', 0))}"
    ]
    if removed:
        lines.append(f"Removed: {removed} item(s)")
    if summary.get("conflicts"):
        lines.append(f"Conflicts: {summary['conflicts']}")
    if summary.get("duration_seconds"):
        lines.append(f"Duration: {_format_duration(summary['duration_seconds'])}")
    return lines


def compose_sync_message(
    kind: str,
    *,
    group_name: str,
    status: str,
    trigger_type: str,
    summary: dict[str, Any],
    message: str | None = None,
    failures: list[dict[str, Any]] | None = None,
    attempt: int = 1,
    next_run_at: float | None = None,
) -> str:
    title = {
        "failed": "FAILED",
        "interrupted": "FAILED",
        "partial": "INCOMPLETE",
        "warning": "WARNING",
        "success": "COMPLETED",
        "no_change": "COMPLETED",
    }[status]
    if kind == "recovered":
        title = "RECOVERED"
    elif kind == "reminder":
        title = "STILL FAILING" if ALERT_LEVELS[status] == "failed" else "WARNING CONTINUES"
    source = "automatic" if trigger_type == "monitor" else "manual"
    lines = [
        f"LocalSync {title} — {platform.node() or 'local computer'}",
        f"Group: {group_name} ({source} run)",
    ]
    if kind == "recovered":
        lines.append("The latest run completed and the backup is up to date again.")
    elif failures:
        lines.append("")
        for failure in failures[:MAX_LISTED_FAILURES]:
            lines.append(f"• {failure['relative_path']}: {failure['message']}")
        if len(failures) > MAX_LISTED_FAILURES:
            lines.append(f"• {len(failures) - MAX_LISTED_FAILURES} more item(s)")
        lines.append("")
    elif message:
        lines.append(f"Details: {message[:1200]}")
    if status != "failed" or summary.get("copies"):
        lines.extend(_result_lines(summary))
    if kind != "recovered" and ALERT_LEVELS[status] == "failed":
        if attempt > 1:
            lines.append(f"Attempts: {attempt}")
        if next_run_at:
            lines.append(f"Next run: {_format_moment(next_run_at)}")
    return "\n".join(lines)


def notify_sync_result(
    database: Database,
    *,
    group_id: int,
    group_name: str,
    status: str,
    trigger_type: str,
    summary: dict[str, Any],
    message: str | None = None,
    failures: list[dict[str, Any]] | None = None,
    attempt: int = 1,
    next_run_at: float | None = None,
    retry_pending: bool = False,
    now: float | None = None,
) -> str:
    """Tell the administrator about a finished run when it is worth an interruption.

    A failure that will be retried automatically stays silent. Returns what was sent:
    ``alert``, ``reminder``, ``recovered``, ``success``, or ``none``.
    """

    now = now or time.time()
    level = ALERT_LEVELS.get(status)
    if level is None or retry_pending:
        return "none"
    signature = "|".join(
        sorted(f"{item['category']}:{item['relative_path']}" for item in failures or [])
    )[:2000] or (message or "")[:500]
    previous = database.get_alert_state(group_id)
    repeat_seconds = database.get_settings()["alert_repeat_hours"] * 3600
    kind: str = decide_alert(previous, level, signature, now, repeat_seconds)
    telegram = _usable_telegram(database)
    if kind == "none" and status == "success":
        kind = "success"
    preference = {
        "recovered": "notify_recovery",
        "success": "notify_sync_success",
    }.get(kind, "notify_sync_failures" if level == "failed" else "notify_sync_warnings")
    # A recovery is also a success, so either preference is a reason to report it.
    wanted = bool(telegram) and (
        telegram[preference] or (kind == "recovered" and telegram["notify_sync_success"])
    )
    if kind != "none" and wanted:
        _deliver_in_background(
            telegram,
            compose_sync_message(
                kind,
                group_name=group_name,
                status=status,
                trigger_type=trigger_type,
                summary=summary,
                message=message,
                failures=failures,
                attempt=attempt,
                next_run_at=next_run_at,
            ),
        )
    if level == "ok":
        if previous and previous["alert_level"] != "ok":
            database.set_alert_state(group_id, "ok", "", None)
    elif kind in {"alert", "reminder"}:
        database.set_alert_state(group_id, level, signature, now if wanted else None)
    return kind if wanted else "none"


def notify_overdue_groups(database: Database, now: float | None = None) -> list[str]:
    """Report scheduled groups that quietly stopped producing good backups."""

    now = now or time.time()
    telegram = _usable_telegram(database)
    if not telegram or not telegram["notify_sync_failures"]:
        return []
    repeat_seconds = database.get_settings()["alert_repeat_hours"] * 3600
    reported = []
    for group in database.list_groups():
        previous = database.get_alert_state(group["id"])
        if not is_overdue(group, now) or (previous or {}).get("alert_level") == "failed":
            continue
        kind = decide_alert(previous, "overdue", "overdue", now, repeat_seconds)
        if kind == "none":
            continue
        last = group["last_success_at"]
        _deliver_in_background(
            telegram,
            "\n".join(
                [
                    f"LocalSync OVERDUE — {platform.node() or 'local computer'}",
                    f"Group: {group['name']}",
                    "There has been no successful run "
                    + (f"since {_format_moment(last)}." if last else "yet."),
                    "Was the computer off or asleep at the scheduled time?",
                ]
            ),
        )
        database.set_alert_state(group["id"], "overdue", "overdue", now)
        reported.append(group["name"])
    return reported


def collect_storage_alert_states(snapshot: dict[str, Any]) -> dict[str, dict[str, Any]]:
    states: dict[str, dict[str, Any]] = {}
    for device in snapshot.get("devices", []):
        roots = " + ".join(device.get("roots") or [])
        device_label = f"{device.get('name') or roots} ({roots})" if roots else str(device.get("name") or "Storage device")
        states[f"device:{device['key']}"] = {
            "label": device_label,
            "level": device.get("own_alert_level") or "healthy",
            "messages": [alert["message"] for alert in device.get("own_alerts", [])],
        }
        for index, member in enumerate(device.get("physical_disks") or []):
            disk_number = member.get("device_id")
            identity = f"Windows disk {disk_number}" if disk_number is not None else f"Physical disk {index + 1}"
            label = f"{identity}: {member.get('name') or 'Unknown disk'}"
            if roots:
                label += f" ({roots})"
            states[f"member:{device['key']}:{member['id']}"] = {
                "label": label,
                "level": member.get("alert_level") or "healthy",
                "messages": [alert["message"] for alert in member.get("alerts", [])],
            }
    return states


def _transition_lines(
    previous: dict[str, dict[str, Any]],
    current: dict[str, dict[str, Any]],
    *,
    notify_recovery: bool,
) -> list[str]:
    lines: list[str] = []
    for key, state in current.items():
        old_level = (previous.get(key) or {}).get("level", "healthy")
        new_level = state["level"]
        if new_level == old_level:
            continue
        if new_level == "healthy":
            if notify_recovery and old_level in {"warning", "critical"}:
                lines.extend([f"RECOVERED — {state['label']}", "• All configured checks are normal."])
            continue
        if old_level == "critical" and new_level == "warning" and not notify_recovery:
            continue
        lines.append(f"{new_level.upper()} — {state['label']}")
        lines.extend(f"• {message}" for message in state["messages"])
    return lines


class StorageAlertService:
    """Periodically notify Telegram only when a storage alert state changes."""

    def __init__(
        self,
        database: Database,
        dashboard: StorageDashboard,
        *,
        sender: Callable[[str, str, str], Any] = send_telegram_message,
    ):
        self.database = database
        self.dashboard = dashboard
        self.sender = sender
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._states: dict[str, dict[str, Any]] = {}

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, name="localsync-storage-alerts", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                interval = self.database.get_settings()["storage_alert_check_interval_seconds"]
            except Exception:
                logger.exception("Could not read the storage alert interval")
                interval = 60
            if self._stop_event.wait(max(10, interval)):
                return
            try:
                self.check_once()
            except Exception:
                logger.exception("Storage alert check failed")

    def check_once(self) -> bool:
        telegram = self.database.get_telegram_settings(include_token=True)
        if not telegram["enabled"] or not telegram["notify_storage_alerts"]:
            self._states = {}
            return False
        if not telegram.get("bot_token") or not telegram.get("chat_id"):
            logger.warning("Telegram notifications are enabled but credentials are incomplete")
            return False
        settings = self.database.get_settings()
        snapshot = self.dashboard.snapshot(
            self.database.list_groups(), thresholds=storage_thresholds(settings), force=True
        )
        current = collect_storage_alert_states(snapshot)
        lines = _transition_lines(
            self._states, current, notify_recovery=telegram["notify_recovery"]
        )
        if lines:
            heading = f"LocalSync storage alert — {platform.node() or 'local computer'}"
            self.sender(telegram["bot_token"], telegram["chat_id"], "\n".join([heading, "", *lines]))
        self._states = current
        return bool(lines)
