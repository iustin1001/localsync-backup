"""Small in-process scheduler for continuously monitored groups."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time

from .database import Database
from .group_service import GroupBusyError, run_saved_group
from .sync_engine import SyncError


logger = logging.getLogger("localsync.monitoring")


class MonitoringService:
    def __init__(self, database: Database, *, poll_seconds: float = 0.5, workers: int = 2):
        self.database = database
        self.poll_seconds = poll_seconds
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="localsync-worker")
        self._last_cleanup_at = 0.0

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="localsync-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread:
            self._thread.join(timeout=5)
        self._executor.shutdown(wait=True, cancel_futures=False)

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                now = time.time()
                if now - self._last_cleanup_at >= 3600:
                    self.database.cleanup_old_runs()
                    self.database.cleanup_expired_sessions()
                    self._last_cleanup_at = now
                for group_id in self.database.due_group_ids(now):
                    if self.database.claim_and_advance_monitor(group_id, now):
                        self._executor.submit(self._run_group, group_id)
            except Exception:
                logger.exception("Monitoring scheduler iteration failed")
            self._stop_event.wait(self.poll_seconds)

    def _run_group(self, group_id: int) -> None:
        group = self.database.get_group(group_id)
        if group is None:
            return
        try:
            run_saved_group(
                self.database,
                group_id,
                trigger_type="monitor",
                confirm_deletions=group["monitor_confirm_deletions"],
                wait_for_lock=False,
            )
        except GroupBusyError:
            logger.info("Group %s is already running; monitor cycle skipped", group_id)
        except SyncError as exc:
            # Expected filesystem/configuration failures are already persisted in
            # group history and do not need a large internal traceback in stdout.
            logger.warning("Monitored synchronization failed for group %s: %s", group_id, exc)
        except Exception:
            # run_saved_group records the detailed failure in SQLite.
            logger.exception("Monitored synchronization failed for group %s", group_id)
