"""Thread-safe live synchronization progress shared by workers and HTTP streams."""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import threading
import time
from typing import Any


BYTE_UPDATE_SECONDS = 0.25
SPEED_WINDOW_SECONDS = 10.0


class ProgressTracker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._states: dict[int, dict[str, Any]] = {}
        self._versions: dict[int, int] = {}
        # Recent (time, bytes) samples per group, used for the speed and remaining time.
        self._samples: dict[int, deque[tuple[float, int]]] = {}

    def _next_version(self, group_id: int) -> int:
        version = self._versions.get(group_id, 0) + 1
        self._versions[group_id] = version
        return version

    def start(self, group_id: int, run_id: int, trigger_type: str) -> None:
        with self._lock:
            self._samples[group_id] = deque()
            self._states[group_id] = {
                "group_id": group_id,
                "run_id": run_id,
                "trigger_type": trigger_type,
                "status": "scanning",
                "active": True,
                "current": 0,
                "total": 0,
                "percent": 0,
                "bytes_done": 0,
                "bytes_total": 0,
                "bytes_per_second": None,
                "seconds_left": None,
                "stopping": False,
                "current_operation": None,
                "started_at": time.time(),
                "finished_at": None,
                "message": "Scanning directories and comparing files...",
                "version": self._next_version(group_id),
            }

    def _update(self, group_id: int, **changes: Any) -> None:
        with self._lock:
            state = self._states.get(group_id)
            if state is not None:
                state.update({**changes, "version": self._next_version(group_id)})

    def message(self, group_id: int, text: str) -> None:
        """Explain what the run is doing right now, for example waiting for a locked file."""

        self._update(group_id, message=text)

    def stopping(self, group_id: int) -> None:
        self._update(group_id, stopping=True, message="Stopping safely...")

    def bytes_copied(self, group_id: int, done: int, total: int) -> None:
        """Record copied bytes. Cheap to call for every block of a large file."""

        now = time.monotonic()
        with self._lock:
            state = self._states.get(group_id)
            samples = self._samples.get(group_id)
            if state is None or samples is None:
                return
            if samples and done < total and now - samples[-1][0] < BYTE_UPDATE_SECONDS:
                return
            if samples and done < samples[-1][1]:
                samples.clear()  # A file is being copied again.
            samples.append((now, done))
            while len(samples) > 2 and now - samples[0][0] > SPEED_WINDOW_SECONDS:
                samples.popleft()
            elapsed = now - samples[0][0]
            speed = (done - samples[0][1]) / elapsed if elapsed >= 1 else None
            state.update(
                {
                    "bytes_done": done,
                    "bytes_total": total,
                    "bytes_per_second": round(speed) if speed else state["bytes_per_second"],
                    "seconds_left": round((total - done) / speed) if speed else None,
                    "percent": round(min(100.0, done * 100 / total), 1) if total else 0,
                    "version": self._next_version(group_id),
                }
            )

    def plan_ready(self, group_id: int, total: int, bytes_total: int = 0) -> None:
        with self._lock:
            state = self._states.get(group_id)
            if state is None:
                return
            state.update(
                {
                    "status": "synchronizing" if total else "finishing",
                    "total": total,
                    "bytes_total": bytes_total,
                    "message": (
                        f"Applying {total} planned operation(s)..."
                        if total
                        else "No file changes are required."
                    ),
                    "version": self._next_version(group_id),
                }
            )

    @staticmethod
    def _percent(state: dict[str, Any], current: int, total: int) -> float:
        """Prefer bytes, because one virtual disk can outweigh a thousand documents."""

        if state["bytes_total"]:
            return round(min(100.0, state["bytes_done"] * 100 / state["bytes_total"]), 1)
        return round(current * 100 / total, 1) if total else 100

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
                    "percent": self._percent(state, current, total),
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
                    "percent": self._percent(state, completed, total),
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
                    "bytes_done": 0,
                    "bytes_total": 0,
                    "bytes_per_second": None,
                    "seconds_left": None,
                    "stopping": False,
                    "current_operation": None,
                    "started_at": None,
                    "finished_at": None,
                    "message": None,
                    "version": self._versions.get(group_id, 0),
                }
            return deepcopy(state)


progress_tracker = ProgressTracker()
