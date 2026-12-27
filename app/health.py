"""Judge whether a group is protected, from its schedule and its latest runs."""

from __future__ import annotations

from typing import Any

from .database import FAILED_STATUSES


DAY = 86400


def longest_gap_seconds(group: dict[str, Any]) -> float:
    """Return the longest time that can pass between two scheduled runs."""

    if group["monitor_schedule_type"] != "calendar":
        return float(group["monitor_interval_seconds"])
    days = sorted(set(group["monitor_weekdays"])) or [0]
    gaps = [
        (days[(position + 1) % len(days)] - day) % 7 or 7 for position, day in enumerate(days)
    ]
    return float(max(gaps) * DAY)


def is_overdue(group: dict[str, Any], now: float) -> bool:
    """Return whether a scheduled group went clearly too long without a good run."""

    if not group["monitoring_enabled"]:
        return False
    # Scheduled backups get half a day of grace, frequent checks at least six hours.
    if group["monitor_schedule_type"] == "calendar":
        allowed = longest_gap_seconds(group) + DAY / 2
    else:
        allowed = max(DAY / 4, 3 * longest_gap_seconds(group))
    since = max(
        group["last_success_at"] or 0,
        group["monitor_started_at"] or group["created_at"] or 0,
    )
    return now - since > allowed


def group_health(group: dict[str, Any], now: float, *, active: bool = False) -> str:
    """Return one word that describes the state of a group.

    ``running``, ``retrying``, ``failing``, ``incomplete``, ``overdue``, ``warning``,
    ``ok``, or ``new`` for a group that has not completed a run yet.
    """

    if active:
        return "running"
    if group["last_status"] in FAILED_STATUSES:
        if group["retry_at"] is not None:
            return "retrying"
        return "incomplete" if group["last_status"] == "partial" else "failing"
    if is_overdue(group, now):
        return "overdue"
    if group["last_success_at"] is None:
        return "new"
    return "warning" if group["last_status"] == "warning" else "ok"
