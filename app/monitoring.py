"""In-process scheduler: automatic runs, retries, recovery, and housekeeping."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time

from .database import Database
from .errors import SyncCancelled
from .group_service import (
    GroupBusyError,
    active_group_ids,
    cancel_all_runs,
    run_saved_group,
)
from .notifications import notify_overdue_groups
from .shadow_copy import ShadowCopyError, ShadowProvider, WindowsShadowProvider
from .sync_engine import SyncError


logger = logging.getLogger("localsync.monitoring")

HOUSEKEEPING_SECONDS = 3600
DATABASE_BACKUP_SECONDS = 86400


class MonitoringService:
    def __init__(
        self,
        database: Database,
        *,
        poll_seconds: float = 0.5,
        workers: int = 2,
        provider: ShadowProvider | None = None,
    ):
        self.database = database
        self.poll_seconds = poll_seconds
        self.provider = provider or WindowsShadowProvider()
        self.last_tick = time.monotonic()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="localsync-worker")
        self._last_housekeeping_at = 0.0
        self._queue_guard = threading.Lock()
        self._queued: set[int] = set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self.last_tick = time.monotonic()
        self._recover()
        self._thread = threading.Thread(target=self._loop, name="localsync-monitor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        # A large copy would otherwise keep the process alive for minutes. The run is
        # recorded as interrupted and tried again after the next start.
        cancel_all_runs("shutdown")
        if self._thread:
            self._thread.join(timeout=5)
        self._executor.shutdown(wait=True, cancel_futures=True)

    @property
    def healthy(self) -> bool:
        """Return whether the scheduler thread is alive and still making progress."""

        return bool(
            self._thread
            and self._thread.is_alive()
            and time.monotonic() - self.last_tick < 120 + self.poll_seconds
        )

    def run_now(self, group_id: int) -> bool:
        """Queue a run outside the schedule. Return whether it was not queued already."""

        return self._submit(group_id, "manual")

    # ----------------------------------------------------------------------- startup

    def _recover(self) -> None:
        try:
            attempts = self.database.get_settings()["retry_attempts"]
            interrupted, retried = self.database.recover_after_restart(
                time.time(), attempts=attempts
            )
            if interrupted:
                logger.warning("%s run(s) were cut off when LocalSync last stopped", interrupted)
            for name in retried:
                logger.info("The last run of %s did not succeed and will be tried again now", name)
        except Exception:
            logger.exception("Could not recover the runs of the previous session")
        self._remove_abandoned_snapshots_in_background(time.time())

    def _remove_abandoned_snapshots_in_background(self, now: float) -> None:
        """Remove snapshots that survived a crash or could not be deleted after a run."""

        # A run that starts from here on creates newer snapshots than the ones listed.
        abandoned = [] if active_group_ids() else self.database.open_shadow_copies(before=now)
        if abandoned:
            threading.Thread(
                target=self._remove_snapshots,
                args=(abandoned,),
                name="localsync-snapshots",
                daemon=True,
            ).start()

    def _remove_snapshots(self, shadow_ids: list[str]) -> None:
        for shadow_id in shadow_ids:
            try:
                self.provider.delete(shadow_id)
                self.database.forget_shadow_copy(shadow_id)
                logger.info("Removed the snapshot %s of an interrupted run", shadow_id)
            except ShadowCopyError as exc:
                logger.warning("%s", exc)
            except Exception:
                logger.exception("Could not remove the snapshot %s", shadow_id)

    # ----------------------------------------------------------------------- scheduling

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            self.last_tick = time.monotonic()
            try:
                now = time.time()
                if now - self._last_housekeeping_at >= HOUSEKEEPING_SECONDS:
                    self._last_housekeeping_at = now
                    self._housekeeping(now)
                for group_id in self.database.due_group_ids(now):
                    with self._queue_guard:
                        # A long copy must not collect a queue of overdue checks behind it.
                        if group_id in self._queued:
                            continue
                    kind = self.database.claim_due_run(group_id, now)
                    if kind:
                        self._submit(group_id, "monitor")
            except Exception:
                logger.exception("Monitoring scheduler iteration failed")
            self._stop_event.wait(self.poll_seconds)

    def _housekeeping(self, now: float) -> None:
        for task in (
            self.database.cleanup_old_runs,
            self.database.cleanup_expired_sessions,
            lambda: self._back_up_database(now),
            lambda: notify_overdue_groups(self.database, now),
            lambda: self._remove_abandoned_snapshots_in_background(now),
        ):
            try:
                task()
            except Exception:
                logger.exception("A housekeeping task failed")

    def _back_up_database(self, now: float) -> None:
        keep = self.database.get_settings()["database_backups_to_keep"]
        last = self.database.latest_backup_at()
        if keep and (last is None or now - last >= DATABASE_BACKUP_SECONDS):
            target = self.database.create_backup(keep=keep)
            logger.info("Backed up the LocalSync database to %s", target.name)

    def _submit(self, group_id: int, trigger_type: str) -> bool:
        with self._queue_guard:
            if group_id in self._queued:
                return False
            self._queued.add(group_id)
        try:
            self._executor.submit(self._run_group, group_id, trigger_type)
        except RuntimeError:  # The executor is already shutting down.
            with self._queue_guard:
                self._queued.discard(group_id)
            return False
        return True

    def _run_group(self, group_id: int, trigger_type: str = "monitor") -> None:
        try:
            group = self.database.get_group(group_id)
            if group is None:
                return
            run_saved_group(
                self.database,
                group_id,
                trigger_type=trigger_type,
                confirm_deletions=group["monitor_confirm_deletions"],
                # Nobody looked at a preview, so the mass deletion limits stay active.
                reviewed=False,
                attempt=group["retry_count"] + 1 if trigger_type == "monitor" else 1,
                wait_for_lock=False,
                provider=self.provider,
            )
        except GroupBusyError:
            logger.info("Group %s is already running; monitor cycle skipped", group_id)
        except (SyncCancelled, SyncError):
            # Expected failures are already stored in the group history and logged
            # by the run itself. They do not need an internal traceback.
            pass
        except Exception:
            # run_saved_group records the detailed failure in SQLite.
            logger.exception("Synchronization of group %s failed unexpectedly", group_id)
        finally:
            with self._queue_guard:
                self._queued.discard(group_id)
