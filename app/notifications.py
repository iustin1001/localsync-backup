"""Telegram delivery and transition-based storage alert monitoring."""

from __future__ import annotations

import json
import logging
import platform
import threading
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .database import Database
from .storage_dashboard import StorageDashboard, storage_thresholds


logger = logging.getLogger("localsync.notifications")


class TelegramNotificationError(Exception):
    """A user-facing Telegram delivery error that never includes the bot token."""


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
        headers={"Content-Type": "application/json", "User-Agent": "LocalSync/3.0"},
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
            description or f"Telegram rejected the request with HTTP {exc.code}."
        ) from exc
    except (URLError, OSError, TimeoutError) as exc:
        reason = getattr(exc, "reason", None)
        raise TelegramNotificationError(
            f"Could not connect to Telegram: {reason or type(exc).__name__}."
        ) from exc
    except (ValueError, AttributeError) as exc:
        raise TelegramNotificationError("Telegram returned an unreadable response.") from exc
    if not isinstance(payload, dict) or not payload.get("ok"):
        description = payload.get("description") if isinstance(payload, dict) else None
        raise TelegramNotificationError(str(description or "Telegram did not accept the message."))
    return payload


def queue_sync_notification(
    database: Database,
    *,
    group_name: str,
    status: str,
    trigger_type: str,
    summary: dict[str, int],
    message: str | None = None,
) -> bool:
    """Deliver a sync-result notification without delaying the synchronization run."""

    try:
        telegram = database.get_telegram_settings(include_token=True)
    except Exception:
        logger.exception("Could not read Telegram settings for a synchronization result")
        return False
    preference = {
        "failed": "notify_sync_failures",
        "warning": "notify_sync_warnings",
        "success": "notify_sync_success",
    }.get(status)
    if (
        not preference
        or not telegram.get("enabled")
        or not telegram.get(preference)
        or not telegram.get("bot_token")
        or not telegram.get("chat_id")
    ):
        return False

    source = "automatic monitor" if trigger_type == "monitor" else "manual run"
    title = {
        "failed": "FAILED",
        "warning": "WARNING",
        "success": "COMPLETED",
    }[status]
    lines = [
        f"LocalSync {title} — {platform.node() or 'local computer'}",
        f"Group: {group_name}",
        f"Trigger: {source}",
    ]
    if status != "failed":
        lines.extend(
            [
                f"Copied: {summary.get('copies', 0)} file(s)",
                f"Created: {summary.get('directories_created', 0)} folder(s)",
                "Removed: "
                f"{summary.get('files_deleted', 0) + summary.get('directories_deleted', 0)} item(s)",
                f"Conflicts: {summary.get('conflicts', 0)}",
            ]
        )
    if message:
        lines.append(f"Details: {message[:1200]}")

    def deliver() -> None:
        try:
            send_telegram_message(
                telegram["bot_token"], telegram["chat_id"], "\n".join(lines)
            )
        except Exception:
            logger.exception("Could not deliver synchronization notification to Telegram")

    threading.Thread(
        target=deliver,
        name="localsync-sync-notification",
        daemon=True,
    ).start()
    return True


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
