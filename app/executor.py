"""Carry out a synchronization plan without giving up at the first obstacle.

Rules that make a run safe to repeat and safe to interrupt:

* A copy is written next to its destination and moved into place only when it is
  complete, so the previous backup survives every kind of failure.
* One failed file never stops the others.
* A file that is in use is retried at the end of the run instead of being copied
  again from the start.
* Nothing is deleted from a destination that had a failure during the same run.
  The old files may be the only complete copy left.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
import logging
import os
from pathlib import Path
import stat
import time
from typing import Callable

from . import file_ops
from .errors import CancelToken, RemoteUnavailable, SourceLost, SyncCancelled, SyncError
from .shadow_copy import SnapshotSession, is_live_file
from .sync_engine import (
    SyncFailure,
    SyncOperation,
    SyncPlan,
    _ensure_no_linked_parent,
    administrator_hint,
)


logger = logging.getLogger("localsync.executor")

SPACE_RESERVE_BYTES = 16 * 1024 * 1024
RECOPY_LIMIT_BYTES = 256 * 1024 * 1024
NOTABLE_FILE_BYTES = 64 * 1024 * 1024
MAX_STORED_FAILURES = 500
QUICK_RETRY_DELAYS = (0.1, 0.4, 1.0)
# Limits for the whole run, so thousands of locked files cannot stall it for hours.
QUICK_RETRY_BUDGET_SECONDS = 60.0
MAX_OWNER_LOOKUPS = 50
_NOT_EMPTY_WINERROR = 145

Progress = Callable[[int, int, SyncOperation], None]


def format_bytes(size: float) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            return f"{value:.0f} {unit}" if unit == "B" or value >= 100 else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


@dataclass
class ExecutionOptions:
    verify_copies: bool = False
    versions_to_keep: int = 0
    # Name of the folder that receives replaced and deleted files of this run.
    run_label: str = ""
    lock_wait_seconds: float = 5.0
    cancel: CancelToken = field(default_factory=CancelToken)
    snapshots: SnapshotSession | None = None


@dataclass
class ExecutionReport:
    completed: list[SyncOperation] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failures: list[SyncFailure] = field(default_factory=list)
    failure_count: int = 0
    deletions_postponed: int = 0
    not_attempted: int = 0
    verified: int = 0
    versions_saved: int = 0

    def add_failure(self, failure: SyncFailure) -> None:
        self.failure_count += 1
        if len(self.failures) < MAX_STORED_FAILURES:
            self.failures.append(failure)


class _ItemFailed(Exception):
    def __init__(self, failure: SyncFailure):
        super().__init__(failure.message)
        self.failure = failure


class _SourceMissing(Exception):
    """The source file was deleted after the scan."""


class _SourceInUse(Exception):
    """The source cannot be read right now and no snapshot is available."""


class _Blocked(Exception):
    """The destination is still in use after the quick retries."""


@dataclass
class _Waiting:
    operation: SyncOperation
    blocked_path: Path
    side: str
    retry: Callable[[], bool]
    discard: Callable[[], None]
    owners: list[str]


class PlanExecutor:
    def __init__(
        self,
        plan: SyncPlan,
        options: ExecutionOptions | None = None,
        *,
        progress: Progress | None = None,
        operation_started: Progress | None = None,
        bytes_progress: Callable[[int, int], None] | None = None,
        status: Callable[[str], None] | None = None,
    ):
        self.plan = plan
        self.options = options or ExecutionOptions()
        self.report = ExecutionReport()
        self._cancel = self.options.cancel
        self._progress = progress
        self._operation_started = operation_started
        self._bytes_progress = bytes_progress
        self._status_callback = status
        self._total = len(plan.operations)
        self._handled = 0
        self._bytes_total = sum(op.size for op in plan.operations if op.action == "copy")
        self._bytes_done = 0
        self._waiting: list[_Waiting] = []
        self._quick_retry_budget = QUICK_RETRY_BUDGET_SECONDS
        self._owner_lookups = 0
        # Destinations that miss a file of this run and therefore must not lose old ones.
        self._incomplete_roots: set[str] = set()
        self._lost_roots: dict[str, int] = {}
        self._remote_pool = None

    # ----------------------------------------------------------------------- run

    def run(self) -> ExecutionReport:
        changes = [op for op in self.plan.operations if not op.action.startswith("delete_")]
        removals = [op for op in self.plan.operations if op.action.startswith("delete_")]
        try:
            for operation in changes:
                self._attempt(operation)
            self._finish_waiting()
            self._remove(removals)
        finally:
            for item in self._waiting:
                item.discard()
            self._waiting.clear()
            if self._remote_pool is not None:
                self._remote_pool.close()
        self._report_lost_roots()
        return self.report

    def _attempt(self, operation: SyncOperation) -> None:
        self._cancel.raise_if_cancelled()
        if operation.root_key in self._lost_roots:
            self._lost_roots[operation.root_key] += 1
            self.report.not_attempted += 1
            self._advance(operation)
            return
        if self._operation_started:
            self._operation_started(self._handled + 1, self._total, operation)
        try:
            completed = self._perform(operation)
        except (SyncCancelled, SourceLost):
            raise
        except _Blocked:
            return
        except _ItemFailed as exc:
            self._fail(operation, exc.failure)
        except RemoteUnavailable as exc:
            self._fail(operation, self._failure(operation, "unavailable", str(exc)))
            self._lost_roots.setdefault(operation.root_key, 0)
        except SyncError as exc:
            self._fail(operation, self._failure(operation, "refused", str(exc)))
        except OSError as exc:
            self._fail(operation, self._explain(operation, exc, "destination"))
        else:
            self._settle(operation, completed)

    def _perform(self, operation: SyncOperation) -> bool:
        if operation.transport == "sftp":
            return self._perform_remote(operation)
        if operation.action == "copy":
            return self._copy(operation)
        if operation.action == "mkdir":
            return self._make_directory(operation)
        return self._delete(operation)

    # ----------------------------------------------------------------------- bookkeeping

    def _advance(self, operation: SyncOperation) -> None:
        self._handled += 1
        if operation.action == "copy":
            self._bytes_done += operation.size
            if self._bytes_progress:
                self._bytes_progress(self._bytes_done, self._bytes_total)

    def _settle(self, operation: SyncOperation, completed: bool) -> None:
        self._advance(operation)
        if completed:
            self.report.completed.append(operation)
            if self._progress:
                self._progress(self._handled, self._total, operation)

    def _fail(self, operation: SyncOperation, failure: SyncFailure) -> None:
        logger.warning(
            "Could not %s %s: %s", operation.action, operation.relative_path, failure.message
        )
        self.report.add_failure(failure)
        self._incomplete_roots.add(operation.root_key)
        self._advance(operation)
        if operation.destination_root and "://" not in operation.destination_root:
            if not os.path.isdir(file_ops.extended_path(operation.destination_root)):
                self._lost_roots.setdefault(operation.root_key, 0)

    def _report_lost_roots(self) -> None:
        for root, skipped in self._lost_roots.items():
            if skipped:
                self.report.add_failure(
                    SyncFailure(
                        relative_path=root,
                        action="scan",
                        category="unavailable",
                        message=(
                            f"This destination stopped being available, so {skipped} "
                            "further change(s) were not attempted."
                        ),
                        path=root,
                    )
                )

    def _status(self, message: str) -> None:
        if self._status_callback:
            self._status_callback(message)

    def _failure(
        self,
        operation: SyncOperation,
        category: str,
        message: str,
        *,
        path: str | None = None,
        locked_by: list[str] | None = None,
    ) -> SyncFailure:
        return SyncFailure(
            relative_path=operation.relative_path,
            action=operation.action,
            category=category,
            message=message,
            path=path or operation.destination,
            size=operation.size,
            locked_by=tuple(locked_by or ()),
        )

    def _explain(self, operation: SyncOperation, exc: OSError, side: str) -> SyncFailure:
        """Translate an operating-system error into something a person can act on."""

        category = file_ops.classify_os_error(exc)
        detail = (exc.strerror or str(exc)).rstrip(".")
        reading = side == "source"
        path = operation.source if reading else operation.destination
        owners: list[str] = []
        if category == "locked":
            owners = self._find_owners(path) if path else []
            message = self._describe_lock(side, owners)
        elif category == "access_denied":
            message = (
                "The operating system denied reading this file."
                if reading
                else "The operating system denied changing the destination. Check its permissions."
            ) + administrator_hint()
        elif category == "disk_full":
            message = "The destination ran out of free space."
        elif category == "unavailable":
            message = f"The drive or network location stopped responding: {detail}."
        elif category == "device_error":
            message = f"The disk reported a read or write error: {detail}. Check the drive's health."
        elif category == "invalid_name":
            message = f"The destination does not accept this file name: {detail}."
        elif category == "missing":
            message = "The file or its folder disappeared while it was being processed."
        else:
            message = f"{detail}."
        return self._failure(operation, category, message, path=path, locked_by=owners)

    def _find_owners(self, path: str | Path) -> list[str]:
        self._owner_lookups += 1
        return file_ops.lock_owners(path) if self._owner_lookups <= MAX_OWNER_LOOKUPS else []

    def _describe_lock(self, side: str, owners: list[str]) -> str:
        program = " and ".join(owners) if owners else "another program"
        if side == "destination":
            return (
                f"The existing backup copy is open in {program}, so it could not be replaced. "
                "The previous copy was kept."
            )
        return f"The source file is in use by {program}. {self._snapshot_advice()}"

    def _snapshot_advice(self) -> str:
        session = self.options.snapshots
        if session is None:
            return "It will be tried again on the next run."
        if session.unavailable:
            return f"No snapshot could be used: {session.unavailable}"
        return "It could not be read from a snapshot either."

    # ----------------------------------------------------------------------- copying

    def _read_path(self, source: Path) -> str:
        session = self.options.snapshots
        return session.read_path(source) if session is not None else os.fspath(source)

    def _reads_live_file(self, source: Path) -> bool:
        session = self.options.snapshots
        return session is None or not session.covers(source)

    def _switch_to_snapshot(self, source: Path, reason: str) -> bool:
        session = self.options.snapshots
        return session is not None and session.activate(source, reason)

    def _copy(self, operation: SyncOperation, *, may_wait: bool = True) -> bool:
        assert operation.source is not None and operation.destination is not None
        source = Path(operation.source)
        destination = Path(operation.destination)
        _ensure_no_linked_parent(destination)
        _ensure_no_linked_parent(source)
        if not self._is_regular_file(self._read_path(source)):
            self._note_missing_source(operation, source)
            return False
        self._require_space(operation)
        os.makedirs(file_ops.extended_path(destination.parent), exist_ok=True)
        temporary = file_ops.new_temporary(destination)
        try:
            self._fill(operation, source, temporary)
        except _SourceMissing:
            file_ops.discard_temporary(temporary)
            self._note_missing_source(operation, source)
            return False
        except _SourceInUse as exc:
            file_ops.discard_temporary(temporary)
            if not may_wait:
                raise
            self._waiting.append(
                _Waiting(
                    operation,
                    source,
                    "source",
                    retry=partial(self._copy, operation, may_wait=False),
                    discard=lambda: None,
                    owners=self._find_owners(source),
                )
            )
            raise _Blocked from exc
        except BaseException:
            file_ops.discard_temporary(temporary)
            raise
        return self._put_in_place(operation, temporary, destination)

    @staticmethod
    def _is_regular_file(path: str) -> bool:
        try:
            details = os.lstat(file_ops.extended_path(path))
        except OSError as exc:
            # A locked or protected file exists. Let the copy itself explain the problem.
            return not isinstance(exc, FileNotFoundError)
        return stat.S_ISREG(details.st_mode) and not file_ops.is_link_stat(details)

    def _note_missing_source(self, operation: SyncOperation, source: Path) -> None:
        root = source.parents[operation.relative_path.count("/")]
        if not os.path.isdir(file_ops.extended_path(root)):
            raise SourceLost(f"The source folder is no longer available: {root}")
        if not os.path.isdir(self._read_path(root)):
            # Windows drops snapshots of a busy drive when their storage runs full.
            raise SourceLost(
                "Windows removed the snapshot while it was being read, usually because the "
                "drive ran out of space reserved for snapshots. Nothing was deleted."
            )
        self._incomplete_roots.add(operation.root_key)
        self.report.warnings.append(
            f"Transient source was unavailable and will be retried: {source}"
        )

    def _require_space(self, operation: SyncOperation) -> None:
        folder = operation.destination_root or os.path.dirname(operation.destination or "")
        available = file_ops.free_bytes(folder)
        if available is not None and operation.size + SPACE_RESERVE_BYTES > available:
            raise _ItemFailed(
                self._failure(
                    operation,
                    "disk_full",
                    f"This file needs {format_bytes(operation.size)}, but the destination has only "
                    f"{format_bytes(available)} free. The new copy is completed before the old one "
                    "is replaced, so both need to fit.",
                )
            )

    def _source_problem(self, read_path: str) -> OSError | None:
        """Open the source again to learn which side of a failed copy is to blame."""

        try:
            with file_ops.open_shared(read_path) as handle:
                handle.read(1)
        except OSError as exc:
            return exc
        return None

    def _fill(self, operation: SyncOperation, source: Path, temporary: Path) -> None:
        """Write a complete copy of the source into the temporary file."""

        attempts = 0
        while True:
            attempts += 1
            read_path = self._read_path(source)
            live = self._reads_live_file(source)
            file_ops.remove_quietly(temporary)
            started_at_bytes = self._bytes_done

            def report(transferred: int) -> None:
                if self._bytes_progress:
                    self._bytes_progress(started_at_bytes + transferred, self._bytes_total)

            matches = True
            try:
                before = os.stat(file_ops.extended_path(read_path))
                written = file_ops.copy_file(
                    read_path, temporary, progress=report, cancel=self._cancel
                )
                if self.options.verify_copies and written == before.st_size:
                    self._status(f"Checking the new copy of {operation.relative_path}")
                    matches = file_ops.files_match(read_path, temporary, cancel=self._cancel)
                after = os.stat(file_ops.extended_path(read_path))
            except OSError as exc:
                problem = exc if file_ops.is_in_use(exc) else self._source_problem(read_path)
                if problem is None:
                    raise
                if isinstance(problem, FileNotFoundError):
                    raise _SourceMissing from exc
                if not file_ops.is_in_use(problem):
                    raise _ItemFailed(self._explain(operation, problem, "source")) from exc
                if live and self._switch_to_snapshot(source, "a source file was in use"):
                    continue
                raise _SourceInUse from exc

            if live and self._version_of(before) != self._version_of(after):
                if self._switch_to_snapshot(source, "a source file changed while it was copied"):
                    continue
                if attempts < 3 and after.st_size <= RECOPY_LIMIT_BYTES:
                    self._cancel.wait(0.3 * attempts)
                    continue
                self._note_changing_source(operation, source, after.st_size)
                return
            if written != after.st_size:
                if attempts < 3:
                    continue
                raise _ItemFailed(
                    self._failure(
                        operation,
                        "incomplete",
                        f"The copy has {written} bytes instead of {after.st_size}. "
                        "The previous copy was kept.",
                    )
                )
            if matches:
                self.report.verified += int(self.options.verify_copies)
                return
            # Some programs change a file without updating its modification time.
            if live and self._switch_to_snapshot(source, "a source file changed while it was copied"):
                continue
            if attempts >= 3:
                raise _ItemFailed(
                    self._failure(
                        operation,
                        "verification",
                        "The copy still differs from the source after three attempts. The previous "
                        "copy was kept. Check the health of both drives.",
                    )
                )

    @staticmethod
    def _version_of(details: os.stat_result) -> tuple[int, int]:
        return details.st_size, details.st_mtime_ns

    def _note_changing_source(self, operation: SyncOperation, source: Path, size: int) -> None:
        logger.info("%s kept changing while it was copied", source)
        # Small files such as logs change all the time and are corrected by the next run.
        if size < NOTABLE_FILE_BYTES and not is_live_file(operation.relative_path):
            return
        self.report.warnings.append(
            f"{operation.relative_path} changed while it was being copied, so this copy may be "
            f"inconsistent. {self._snapshot_advice()}"
        )

    # ----------------------------------------------------------------------- putting in place

    def _put_in_place(self, operation: SyncOperation, temporary: Path, destination: Path) -> bool:
        place = partial(self._replace, operation, temporary, destination)
        try:
            self._with_quick_retries(place)
        except OSError as exc:
            if file_ops.is_in_use(exc):
                self._waiting.append(
                    _Waiting(
                        operation,
                        destination,
                        "destination",
                        retry=place,
                        discard=partial(file_ops.discard_temporary, temporary),
                        owners=self._find_owners(destination),
                    )
                )
                raise _Blocked from exc
            failure = self._explain(operation, exc, "destination")
            file_ops.discard_temporary(temporary)
            raise _ItemFailed(failure) from exc
        except BaseException:
            file_ops.discard_temporary(temporary)
            raise
        return True

    def _with_quick_retries(self, action: Callable[[], object]) -> None:
        """Most locks last milliseconds, for example while a scanner looks at a file."""

        for delay in QUICK_RETRY_DELAYS:
            try:
                action()
                return
            except OSError as exc:
                if (
                    file_ops.classify_os_error(exc) not in {"locked", "access_denied"}
                    or self._quick_retry_budget <= 0
                ):
                    raise
            self._quick_retry_budget -= delay
            self._cancel.wait(delay)
        action()

    def _replace(self, operation: SyncOperation, temporary: Path, destination: Path) -> bool:
        archived = self._archive(operation, destination)
        try:
            file_ops.replace_file(temporary, destination)
        except OSError:
            if archived is not None:
                file_ops.replace_file(archived, destination)
                self.report.versions_saved -= 1
            raise
        file_ops.release_temporary(temporary)
        return True

    def _archive(self, operation: SyncOperation, destination: Path) -> Path | None:
        """Move the current backup copy into the folder with previous versions."""

        if self.options.versions_to_keep <= 0 or not operation.destination_root:
            return None
        if not os.path.lexists(file_ops.extended_path(destination)):
            return None
        root = Path(operation.destination_root)
        target = (
            root
            / file_ops.VERSIONS_DIRECTORY
            / self.options.run_label
            / destination.relative_to(root)
        )
        os.makedirs(file_ops.extended_path(target.parent), exist_ok=True)
        file_ops.replace_file(destination, target)
        self.report.versions_saved += 1
        return target

    def _finish_waiting(self) -> None:
        """Give files that were in use another chance after everything else is done."""

        if not self._waiting:
            return
        deadline = time.monotonic() + self.options.lock_wait_seconds
        delay = 0.5
        while self._waiting:
            count = len(self._waiting)
            self._status(
                f"Waiting for {count} file{'s' if count != 1 else ''} in use by another program"
            )
            items, self._waiting = self._waiting, []
            for position, item in enumerate(items):
                try:
                    completed = item.retry()
                except (SyncCancelled, SourceLost):
                    self._waiting.extend(items[position:])
                    raise
                except _Blocked:
                    # Copied now, but its destination is in use: it is in the list again.
                    continue
                except _SourceInUse:
                    self._waiting.append(item)
                except _ItemFailed as exc:
                    item.discard()
                    self._fail(item.operation, exc.failure)
                except SyncError as exc:
                    item.discard()
                    self._fail(item.operation, self._failure(item.operation, "refused", str(exc)))
                except OSError as exc:
                    if file_ops.is_in_use(exc):
                        self._waiting.append(item)
                        continue
                    failure = self._explain(item.operation, exc, item.side)
                    item.discard()
                    self._fail(item.operation, failure)
                else:
                    self._settle(item.operation, completed)
            remaining = deadline - time.monotonic()
            if not self._waiting or remaining <= 0:
                break
            self._cancel.wait(min(delay, remaining))
            delay = min(delay * 2, 10.0)

        blocked, self._waiting = self._waiting, []
        for item in blocked:
            owners = item.owners or self._find_owners(item.blocked_path)
            item.discard()
            self._fail(
                item.operation,
                self._failure(
                    item.operation,
                    "locked",
                    self._describe_lock(item.side, owners),
                    path=str(item.blocked_path),
                    locked_by=owners,
                ),
            )

    # ----------------------------------------------------------------------- folders and deletions

    def _make_directory(self, operation: SyncOperation) -> bool:
        assert operation.destination is not None
        destination = Path(operation.destination)
        _ensure_no_linked_parent(destination)
        text = file_ops.extended_path(destination)
        existed = os.path.isdir(text)
        os.makedirs(text, exist_ok=True)
        return not existed

    def _remove(self, removals: list[SyncOperation]) -> None:
        by_root: dict[str, list[SyncOperation]] = {}
        for operation in removals:
            by_root.setdefault(operation.root_key, []).append(operation)
        for root, operations in by_root.items():
            if root in self._incomplete_roots or root in self._lost_roots:
                self.report.deletions_postponed += len(operations)
                for operation in operations:
                    self._advance(operation)
                continue
            for operation in operations:
                self._attempt(operation)

    def _delete(self, operation: SyncOperation) -> bool:
        assert operation.destination is not None
        destination = Path(operation.destination)
        _ensure_no_linked_parent(destination)
        if not os.path.lexists(file_ops.extended_path(destination)):
            return False
        if file_ops.is_link_like(destination):
            self.report.warnings.append(f"Skipped symbolic link: {destination}")
            return False
        if operation.action == "delete_dir":
            try:
                file_ops.remove_directory(destination)
            except OSError as exc:
                not_empty = getattr(exc, "winerror", None) == _NOT_EMPTY_WINERROR or bool(
                    self._directory_has_entries(destination)
                )
                if not not_empty:
                    raise
                self.report.warnings.append(f"Directory was not empty and was kept: {destination}")
                return False
            return True

        def discard() -> None:
            if self._archive(operation, destination) is None:
                file_ops.remove_file(destination)

        self._with_quick_retries(discard)
        return True

    @staticmethod
    def _directory_has_entries(path: Path) -> bool:
        try:
            with os.scandir(file_ops.extended_path(path)) as entries:
                return next(entries, None) is not None
        except OSError:
            return False

    # ----------------------------------------------------------------------- SFTP

    def _perform_remote(self, operation: SyncOperation) -> bool:
        if self._remote_pool is None:
            from .sftp_sync import SFTPExecutionPool

            self._remote_pool = SFTPExecutionPool(
                self.plan.remote_contexts,
                read_path=lambda source: self._read_path(Path(source)),
                place=self._put_in_place,
                cancel=self._cancel,
                bytes_progress=self._remote_bytes,
            )
        if operation.action == "copy" and "://" not in (operation.source or "://"):
            self._make_source_readable(operation)
        if operation.action == "copy" and "://" not in (operation.destination or "://"):
            self._require_space(operation)
        completed, warnings = self._remote_pool.execute(operation)
        self.report.warnings.extend(warnings)
        return completed

    def _remote_bytes(self, transferred: int) -> None:
        if self._bytes_progress:
            self._bytes_progress(self._bytes_done + transferred, self._bytes_total)

    def _make_source_readable(self, operation: SyncOperation) -> None:
        """Check a local source before uploading, and use a snapshot when it is locked."""

        source = Path(operation.source or "")
        problem = self._source_problem(self._read_path(source))
        if problem is None or isinstance(problem, FileNotFoundError):
            return
        if (
            file_ops.is_in_use(problem)
            and self._reads_live_file(source)
            and self._switch_to_snapshot(source, "a source file was in use")
        ):
            return
        raise _ItemFailed(self._explain(operation, problem, "source"))
