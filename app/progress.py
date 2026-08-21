"""Thread-safe live synchronization progress shared by workers and HTTP streams."""

from __future__ import annotations

from copy import deepcopy
import threading
import time
from typing import Any


class ProgressTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[int, dict[str, Any]] = {}
        self._versions: dict[int, int] = {}

    def _next_version(self, group_id: int) -> int:
        version = self._versions.get(group_id, 0) + 1
        self._versions[group_id] = version
        return version

    def start(self, group_id: int, run_id: int, trigger_type: str) -> None:
        with self._lock:
            self._states[group_id] = {
                "group_id": group_id,
                "run_id": run_id,
                "trigger_type": trigger_type,
                "status": "scanning",
                "active": True,
                "current": 0,
                "total": 0,
                "percent": 0,
                "current_operation": None,
                "started_at": time.time(),
                "finished_at": None,
                "message": "Scanning directories and comparing files...",
                "version": self._next_version(group_id),
            }

    def plan_ready(self, group_id: int, total: int) -> None:
        with self._lock:
            state = self._states.get(group_id)
            if state is None:
                return
            state.update(
                {
                    "status": "synchronizing" if total else "finishing",
                    "total": total,
                    "message": (
                        f"Applying {total} planned operation(s)..."
                        if total
                        else "No file changes are required."
                    ),
                    "version": self._next_version(group_id),
                }
            )

    def advance(
        self,
        group_id: int,
        current: int,
        total: int,
        operation: dict[str, Any],
    ) -> None:
        with self._lock:
            state = self._states.get(group_id)
            if state is None:
                return
            state.update(
                {
                    "status": "synchronizing",
                    "current": current,
                    "total": total,
                    "percent": round(current * 100 / total, 1) if total else 100,
                    "current_operation": deepcopy(operation),
                    "message": operation.get("reason") or "Applying file change...",
                    "version": self._next_version(group_id),
                }
            )

    def operation_started(
        self,
        group_id: int,
        index: int,
        total: int,
        operation: dict[str, Any],
    ) -> None:
        with self._lock:
            state = self._states.get(group_id)
            if state is None:
                return
            completed = max(0, index - 1)
            state.update(
                {
                    "status": "synchronizing",
                    "current": completed,
                    "total": total,
                    "percent": round(completed * 100 / total, 1) if total else 100,
                    "current_operation": deepcopy(operation),
                    "message": operation.get("reason") or "Applying file change...",
                    "version": self._next_version(group_id),
                }
            )

    def finish(self, group_id: int, status: str, message: str | None = None) -> None:
        with self._lock:
            state = self._states.get(group_id)
            if state is None:
                return
            if status in {"success", "warning", "no_change"}:
                state["percent"] = 100
            state.update(
                {
                    "status": status,
                    "active": False,
                    "finished_at": time.time(),
                    "message": message,
                    "version": self._next_version(group_id),
                }
            )

    def get(self, group_id: int) -> dict[str, Any]:
        with self._lock:
            state = self._states.get(group_id)
            if state is None:
                return {
                    "group_id": group_id,
                    "run_id": None,
                    "trigger_type": None,
                    "status": "idle",
                    "active": False,
                    "current": 0,
                    "total": 0,
                    "percent": 0,
                    "current_operation": None,
                    "started_at": None,
                    "finished_at": None,
                    "message": None,
                    "version": self._versions.get(group_id, 0),
                }
            return deepcopy(state)


progress_tracker = ProgressTracker()
