"""Planning and execution services for persisted multi-path groups."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import threading
import time
from typing import Any

from . import file_ops
from .database import FAILED_STATUSES, Database
from .errors import CancelToken, SafetyStop, SyncCancelled
from .executor import MAX_STORED_FAILURES, ExecutionOptions, PlanExecutor, format_bytes
from .notifications import notify_sync_result
from .progress import progress_tracker
from .shadow_copy import (
    ShadowProvider,
    SnapshotSession,
    WindowsShadowProvider,
    is_live_file,
)
from .sync_engine import (
    Reader,
    SyncError,
    SyncPlan,
    describe_failures,
    normalize_group_roots,
    plan_multi_way,
    plan_one_to_many,
    snapshot,
)
from .sftp_sync import parse_sftp_uri, plan_sftp_one_way, plan_sftp_to_many


logger = logging.getLogger("localsync.runs")

VERSION_LABEL_FORMAT = "%Y-%m-%d_%H-%M-%S"
VERSION_LABEL_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")
# A few files may always be removed, however small the backup is.
MASS_DELETION_MINIMUM = 10
# Groups that are checked every few seconds may not create a snapshot every time.
FREQUENT_CHECK_SECONDS = 300
FREQUENT_SNAPSHOT_PAUSE_SECONDS = 900


class GroupBusyError(SyncError):
    """Raised when the same group is already synchronizing."""


@dataclass
class RunResult:
    """Everything a caller needs to know about a finished run."""

    group: dict[str, Any]
    roots_a: list[Path]
    roots_b: list[Path | str]
    plan: SyncPlan
    status: str
    completed: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)
    message: str | None = None


_registry_guard = threading.Lock()
_group_locks: dict[int, threading.Lock] = {}
_active_runs: dict[int, CancelToken] = {}
_last_frequent_snapshot: dict[int, float] = {}


def _lock_for_group(group_id: int) -> threading.Lock:
    with _registry_guard:
        return _group_locks.setdefault(group_id, threading.Lock())


def active_group_ids() -> set[int]:
    with _registry_guard:
        return set(_active_runs)


def cancel_group_run(group_id: int, reason: str = "user") -> bool:
    """Ask a running group to stop. Return whether it was running."""

    with _registry_guard:
        token = _active_runs.get(group_id)
    if token is None:
        return False
    progress_tracker.stopping(group_id)
    token.cancel(reason)
    return True


def cancel_all_runs(reason: str) -> None:
    for group_id in active_group_ids():
        cancel_group_run(group_id, reason)


def _completed_summary(
    operations: list[dict[str, Any]], conflict_count: int = 0
) -> dict[str, Any]:
    return {
        "total": len(operations),
        "copies": sum(item["action"] == "copy" for item in operations),
        "directories_created": sum(item["action"] == "mkdir" for item in operations),
        "files_deleted": sum(item["action"] == "delete_file" for item in operations),
        "directories_deleted": sum(item["action"] == "delete_dir" for item in operations),
        "bytes_to_copy": sum(
            item.get("size", 0) for item in operations if item["action"] == "copy"
        ),
        "conflicts": conflict_count,
    }


def _build_local_group_plan(
    group: dict[str, Any],
    *,
    deadline: float | None = None,
    reader: Reader | None = None,
    cancel: CancelToken | None = None,
) -> tuple[list[Path], list[Path], SyncPlan]:
    mode = group["mode"]
    roots_a, roots_b = normalize_group_roots(
        group["paths_a"],
        group["paths_b"],
        optional_side={"a_to_b": "B", "b_to_a": "A"}.get(mode),
    )
    if mode == "a_to_b":
        if len(roots_a) != 1:
            raise SyncError("A → B groups require exactly one Directory A source.")
        plan = plan_one_to_many(
            roots_a[0],
            roots_b,
            delete_extras=group["delete_extras"],
            exclusions=group["exclusions"],
            deadline=deadline,
            reader=reader,
            cancel=cancel,
        )
    elif mode == "b_to_a":
        if len(roots_b) != 1:
            raise SyncError("B → A groups require exactly one Directory B source.")
        plan = plan_one_to_many(
            roots_b[0],
            roots_a,
            delete_extras=group["delete_extras"],
            exclusions=group["exclusions"],
            deadline=deadline,
            reader=reader,
            cancel=cancel,
        )
    elif mode == "two_way":
        plan = plan_multi_way(
            roots_a,
            roots_b,
            conflict_policy=group["conflict_policy"],
            exclusions=group["exclusions"],
            deadline=deadline,
            reader=reader,
            cancel=cancel,
        )
    else:
        raise SyncError(f"Unsupported synchronization mode: {mode}")
    return roots_a, roots_b, plan


def build_group_plan(
    group: dict[str, Any],
    *,
    database: Database | None = None,
    deadline: float | None = None,
    reader: Reader | None = None,
    cancel: CancelToken | None = None,
) -> tuple[list[Path], list[Path | str], SyncPlan]:
    """Build a local plan plus any pinned-host-key SFTP destinations."""

    remote_a = [value for value in group["paths_a"] if parse_sftp_uri(value)]
    remote_b = [value for value in group["paths_b"] if parse_sftp_uri(value)]
    if not remote_a and not remote_b:
        return _build_local_group_plan(group, deadline=deadline, reader=reader, cancel=cancel)
    if remote_a or group["mode"] == "two_way":
        raise SyncError(
            "SFTP is supported as an A → B destination or as the B source in B → A groups."
        )

    local_a = [value for value in group["paths_a"] if not parse_sftp_uri(value)]
    local_b = [value for value in group["paths_b"] if not parse_sftp_uri(value)]
    roots_a, local_roots_b = normalize_group_roots(local_a, local_b)
    if group["mode"] == "b_to_a":
        if len(remote_b) != 1 or local_roots_b:
            raise SyncError("A B → A group requires exactly one local or SFTP B source.")
        if database is None:
            raise SyncError("The SFTP endpoint database is unavailable.")
        parsed_source = parse_sftp_uri(remote_b[0])
        assert parsed_source is not None
        endpoint_id, remote_path = parsed_source
        endpoint = database.get_remote_endpoint(endpoint_id, include_secrets=True)
        if endpoint is None:
            raise SyncError(f"SFTP endpoint {endpoint_id} no longer exists.")
        plan = plan_sftp_to_many(
            endpoint,
            remote_path,
            roots_a,
            target_id=1,
            delete_extras=group["delete_extras"],
            exclusions=group["exclusions"],
            deadline=deadline,
        )
        return roots_a, remote_b, plan
    if len(roots_a) != 1:
        raise SyncError("A → B groups require exactly one local Directory A source.")
    source_state = snapshot(
        roots_a[0], group["exclusions"], deadline=deadline, reader=reader, cancel=cancel
    )
    plan = (
        plan_one_to_many(
            roots_a[0],
            local_roots_b,
            delete_extras=group["delete_extras"],
            exclusions=group["exclusions"],
            deadline=deadline,
            cancel=cancel,
            source_snapshot=source_state,
        )
        if local_roots_b
        else SyncPlan()
    )
    if database is None:
        raise SyncError("The SFTP endpoint database is unavailable.")
    for target_id, uri in enumerate(remote_b, start=1):
        parsed = parse_sftp_uri(uri)
        assert parsed is not None
        endpoint_id, remote_path = parsed
        endpoint = database.get_remote_endpoint(endpoint_id, include_secrets=True)
        if endpoint is None:
            raise SyncError(f"SFTP endpoint {endpoint_id} no longer exists.")
        plan.extend(
            plan_sftp_one_way(
                roots_a[0],
                endpoint,
                remote_path,
                target_id=target_id,
                delete_extras=group["delete_extras"],
                exclusions=group["exclusions"],
                deadline=deadline,
                source_snapshot=source_state,
            )
        )
    return roots_a, [*local_roots_b, *remote_b], plan


def prune_versions(root: Path, keep: int) -> int:
    """Delete the oldest folders with previous versions. Return how many were removed."""

    folder = root / file_ops.VERSIONS_DIRECTORY
    if keep <= 0 or file_ops.is_link_like(folder) or not folder.is_dir():
        return 0

    def make_writable_and_retry(function, path, _details) -> None:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD | stat.S_IEXEC)
        function(path)

    # Python 3.12 renamed this argument and deprecated the old name.
    on_error = {"onexc" if sys.version_info >= (3, 12) else "onerror": make_writable_and_retry}
    labels = sorted(
        (entry.name for entry in folder.iterdir() if VERSION_LABEL_PATTERN.match(entry.name)),
        reverse=True,
    )
    removed = 0
    for label in labels[keep:]:
        target = folder / label
        if file_ops.is_link_like(target) or not target.is_dir():
            continue
        try:
            shutil.rmtree(file_ops.extended_path(target), **on_error)
            removed += 1
        except OSError as exc:
            logger.warning("Could not remove the old version folder %s: %s", target, exc)
    return removed


class _GroupRun:
    """One run of a saved group, from the first scan to the notification."""

    def __init__(
        self,
        database: Database,
        group: dict[str, Any],
        *,
        trigger_type: str,
        confirm_deletions: bool,
        reviewed: bool,
        attempt: int,
        cancel: CancelToken,
        provider: ShadowProvider,
    ):
        self.database = database
        self.group = group
        self.group_id: int = group["id"]
        self.trigger_type = trigger_type
        self.confirm_deletions = confirm_deletions
        self.reviewed = reviewed
        self.attempt = attempt
        self.cancel = cancel
        self.provider = provider
        self.settings = database.get_settings()
        self.started_at = time.time()
        self.run_id = 0
        self.plan: SyncPlan | None = None
        self.executor: PlanExecutor | None = None
        # Shown with the run without turning its result into a warning.
        self.information: list[str] = []
        self.missing_snapshot: str | None = None
        self.snapshot_used = False
        # Groups checked every few seconds must not flood the history, the log, or VSS.
        self.checked_often = (
            trigger_type == "monitor"
            and group["monitor_schedule_type"] == "interval"
            and group["monitor_interval_seconds"] < FREQUENT_CHECK_SECONDS
        )

    # ----------------------------------------------------------------------- phases

    def execute(self) -> RunResult:
        self.run_id = self.database.start_run(
            self.group_id, self.group["name"], self.trigger_type, attempt=self.attempt
        )
        progress_tracker.start(self.group_id, self.run_id, self.trigger_type)
        try:
            with file_ops.keep_system_awake(), self._snapshot_session() as session:
                roots_a, roots_b, plan = self._build_plan(session)
                self.plan = plan
                self._remove_leftovers(plan)
                self._check_deletions(plan)
                size = plan.summary["bytes_to_copy"]
                progress_tracker.plan_ready(self.group_id, len(plan.operations), size)
                if plan.operations:
                    logger.info(
                        "%s: %s change(s) to make, %s to copy (%s run %s, attempt %s)",
                        self.group["name"], len(plan.operations), format_bytes(size),
                        self.trigger_type, self.run_id, self.attempt,
                    )
                self.executor = self._create_executor(plan, session)
                try:
                    self.executor.run()
                finally:
                    self.snapshot_used = session.active
            self._prune_versions(plan)
            return self._finish(roots_a, roots_b, plan)
        except SyncCancelled as exc:
            status = "interrupted" if exc.reason == "shutdown" else "cancelled"
            self._close(status, str(exc), failures=[])
            raise
        except Exception as exc:
            if not isinstance(exc, SyncError):
                logger.exception("Run %s of %s failed", self.run_id, self.group["name"])
            self._close("failed", str(exc), failures=[], retry=not isinstance(exc, SafetyStop))
            raise

    def _snapshot_session(self) -> SnapshotSession:
        mode = self.group["snapshot_mode"]
        off_reason = None
        if mode == "auto" and self.checked_often:
            last = _last_frequent_snapshot.get(self.group_id)
            if last is not None and time.monotonic() - last < FREQUENT_SNAPSHOT_PAUSE_SECONDS:
                mode = "off"
                off_reason = "This group is checked too often to create a snapshot every time."

        def note_creation(volume: str) -> None:
            if self.checked_often:
                _last_frequent_snapshot[self.group_id] = time.monotonic()
            progress_tracker.message(self.group_id, f"Creating a snapshot of {volume}")

        return SnapshotSession(
            self.provider,
            mode=mode,
            recorder=self.database,
            on_create=note_creation,
            off_reason=off_reason,
        )

    def _local_sources(self) -> list[str]:
        sides = {"a_to_b": ["paths_a"], "b_to_a": ["paths_b"]}.get(
            self.group["mode"], ["paths_a", "paths_b"]
        )
        # Links are resolved first: the files may live on another drive than the link.
        return [
            str(Path(path).expanduser().resolve())
            for side in sides
            for path in self.group[side]
            if parse_sftp_uri(path) is None
        ]

    def _build_plan(
        self, session: SnapshotSession
    ) -> tuple[list[Path], list[Path | str], SyncPlan]:
        def build() -> tuple[list[Path], list[Path | str], SyncPlan]:
            return build_group_plan(
                self.group, database=self.database, reader=session.read_path, cancel=self.cancel
            )

        if session.mode == "always":
            for source in self._local_sources():
                if os.path.isdir(source):
                    session.activate(source, "this group always uses a snapshot")
            if not session.active and session.unavailable:
                self.missing_snapshot = (
                    f"The live files were copied without a snapshot. {session.unavailable}"
                )
        built = build()
        if session.mode != "auto" or session.active:
            return built
        live = [
            operation.source
            for operation in built[2].operations
            if operation.action == "copy"
            and operation.source
            and parse_sftp_uri(operation.source) is None
            and is_live_file(operation.relative_path)
        ]
        # A virtual machine or database is only useful as a set from one moment. Scan
        # again inside the snapshot, so the plan describes that same moment as well.
        created = [
            session.activate(source, "virtual machine or database files are copied")
            for source in live
        ]
        if any(created):
            return build()
        if live and session.unavailable:
            self.information.append(
                "Virtual machine or database files were copied without a snapshot. "
                + session.unavailable
            )
        return built

    def _remove_leftovers(self, plan: SyncPlan) -> None:
        removed, size = file_ops.remove_stale_temporaries(plan.leftovers)
        if removed:
            logger.info("Removed %s unfinished copies (%s)", removed, format_bytes(size))
            self.information.append(
                f"Removed {removed} unfinished copy file(s) ({format_bytes(size)}) left behind by "
                "an interrupted run."
            )

    def _check_deletions(self, plan: SyncPlan) -> None:
        deletions = Counter(
            operation.root_key
            for operation in plan.operations
            if operation.action == "delete_file"
        )
        if not self.confirm_deletions and any(
            operation.action.startswith("delete_") for operation in plan.operations
        ):
            raise SafetyStop("Deletion confirmation is required before mirror operations can run.")
        if self.reviewed or not deletions:
            return
        advice = (
            "Nothing was changed. If this is intended, open the group, select Preview, and "
            "confirm the deletions there."
        )
        if plan.source_is_empty:
            raise SafetyStop(
                f"Safety stop: the source folder is empty, but the backup still has "
                f"{sum(deletions.values())} file(s) that would be deleted. {advice}"
            )
        limit = self.settings["mirror_delete_limit_percent"]
        for root, count in deletions.items():
            existing = plan.destination_files.get(root, 0)
            if limit < 100 and count >= MASS_DELETION_MINIMUM and count * 100 > existing * limit:
                raise SafetyStop(
                    f"Safety stop: this run would delete {count} of {existing} files from the "
                    f"backup, more than the limit of {limit}%. {advice}"
                )

    def _create_executor(self, plan: SyncPlan, session: SnapshotSession) -> PlanExecutor:
        lock_wait = float(self.settings["lock_wait_seconds"])
        if self.trigger_type == "monitor" and self.group["monitor_schedule_type"] == "interval":
            # Waiting longer than the interval would only delay the next check.
            lock_wait = min(lock_wait, max(2.0, float(self.group["monitor_interval_seconds"])))
        return PlanExecutor(
            plan,
            ExecutionOptions(
                verify_copies=self.group["verify_copies"],
                versions_to_keep=self.group["versions_to_keep"],
                run_label=datetime.fromtimestamp(self.started_at).strftime(VERSION_LABEL_FORMAT),
                lock_wait_seconds=lock_wait,
                cancel=self.cancel,
                snapshots=session,
            ),
            progress=lambda index, total, operation: progress_tracker.advance(
                self.group_id, index, total, operation.to_dict()
            ),
            operation_started=lambda index, total, operation: progress_tracker.operation_started(
                self.group_id, index, total, operation.to_dict()
            ),
            bytes_progress=lambda done, total: progress_tracker.bytes_copied(
                self.group_id, done, total
            ),
            status=lambda text: progress_tracker.message(self.group_id, text),
        )

    def _prune_versions(self, plan: SyncPlan) -> None:
        keep = self.group["versions_to_keep"]
        assert self.executor is not None
        if keep <= 0 or not self.executor.report.versions_saved:
            return
        for root in {operation.destination_root for operation in plan.operations}:
            if root and parse_sftp_uri(root) is None:
                prune_versions(Path(root), keep)

    # ----------------------------------------------------------------------- results

    def _finish(
        self, roots_a: list[Path], roots_b: list[Path | str], plan: SyncPlan
    ) -> RunResult:
        assert self.executor is not None
        report = self.executor.report
        failure_count = len(plan.problems) + report.failure_count
        failures = [
            failure.to_dict()
            for failure in [*report.failures, *plan.problems][:MAX_STORED_FAILURES]
        ]
        completed = [operation.to_dict() for operation in report.completed]
        warnings = list(report.warnings)
        if self.missing_snapshot and any(item["action"] == "copy" for item in completed):
            warnings.insert(0, self.missing_snapshot)
        messages: list[str] = []
        if failure_count:
            status = "failed" if report.failure_count and not completed else "partial"
            messages.append(
                f"{failure_count} item(s) could not be processed. "
                + describe_failures([*report.failures, *plan.problems])
            )
        elif plan.conflicts or warnings:
            status = "warning"
        else:
            status = "success" if completed else "no_change"
        if plan.conflicts:
            messages.append(f"{len(plan.conflicts)} unresolved conflict(s) were skipped.")
        messages.extend(warnings)
        if report.deletions_postponed:
            messages.append(
                f"{report.deletions_postponed} old item(s) were kept until every file has been "
                "copied."
            )
        only_disappeared = bool(warnings) and all(
            warning.startswith("Transient source was unavailable") for warning in warnings
        )
        if status == "warning" and only_disappeared and not completed and not plan.conflicts:
            # A source that disappears between scan and copy is retried silently.
            status = "no_change"
        message = " ".join([*messages, *self.information]) or None
        summary = self._close(status, message, failures=failures, warnings=warnings)
        return RunResult(
            group=self.group,
            roots_a=roots_a,
            roots_b=roots_b,
            plan=plan,
            status=status,
            completed=completed,
            warnings=warnings,
            failures=failures,
            summary=summary,
            message=message,
        )

    def _close(
        self,
        status: str,
        message: str | None,
        *,
        failures: list[dict[str, Any]],
        warnings: list[str] | None = None,
        retry: bool = True,
    ) -> dict[str, Any]:
        """Store the outcome, plan the next attempt, and tell the administrator."""

        now = time.time()
        plan = self.plan or SyncPlan()
        report = self.executor.report if self.executor else None
        operations = [operation.to_dict() for operation in report.completed] if report else []
        summary = _completed_summary(operations, len(plan.conflicts))
        summary.update(
            failures=len(plan.problems) + (report.failure_count if report else 0),
            deletions_postponed=report.deletions_postponed if report else 0,
            verified=report.verified if report else 0,
            versions_saved=report.versions_saved if report else 0,
            snapshot=self.snapshot_used,
            duration_seconds=round(now - self.started_at, 1),
        )
        repeated = (
            self.checked_often
            and not operations
            and self.database.previous_result(self.group_id, self.run_id) == (status, message)
        )
        if status == "no_change" or repeated:
            # Frequent checks should not fill the history with runs that changed nothing
            # or report the same problem again. The group remembers that it was checked.
            self.database.delete_run(self.run_id)
        else:
            self.database.finish_run(
                self.run_id,
                status,
                summary=summary,
                message=message,
                operations=operations,
                conflicts=[conflict.to_dict() for conflict in plan.conflicts],
                warnings=warnings or [],
                failures=failures,
            )
        self.database.record_outcome(self.group_id, status, now)
        retry_pending = self._plan_retry(status, now, allowed=retry)
        progress_tracker.finish(
            self.group_id,
            status,
            message
            or ("No changes were required." if status == "no_change" else "Synchronization completed."),
        )
        if repeated or status == "no_change":
            level = logging.DEBUG
        else:
            level = logging.WARNING if status in FAILED_STATUSES else logging.INFO
        logger.log(
            level,
            "%s: %s, %s copied (%s) in %.0f s%s",
            self.group["name"],
            status,
            summary["copies"],
            format_bytes(summary["bytes_to_copy"]),
            summary["duration_seconds"],
            f". {message}" if message else "",
        )
        try:
            group = self.database.get_group(self.group_id) or self.group
            notify_sync_result(
                self.database,
                group_id=self.group_id,
                group_name=self.group["name"],
                status=status,
                trigger_type=self.trigger_type,
                summary=summary,
                message=message,
                failures=failures,
                attempt=self.attempt,
                next_run_at=group["retry_at"] or group["next_run_at"],
                retry_pending=retry_pending,
                now=now,
            )
        except Exception:
            logger.exception("Could not process the notification for %s", self.group["name"])
        return summary

    def _worth_retrying(self, status: str) -> bool:
        """Missing permissions do not fix themselves, most other problems can."""

        if status == "partial" and self.plan is not None and self.executor is not None:
            return bool(self.executor.report.failure_count) or any(
                problem.category != "access_denied" for problem in self.plan.problems
            )
        return status in {"failed", "partial"}

    def _plan_retry(self, status: str, now: float, *, allowed: bool) -> bool:
        """Schedule another attempt. Return whether alerting can wait for its result."""

        if self.trigger_type != "monitor" or not self._worth_retrying(status):
            return False
        # Without permission to retry, a frequently checked group still slows down.
        attempts = self.settings["retry_attempts"] if allowed else 0
        next_attempt = self.database.plan_next_attempt(
            self.group_id,
            now,
            attempts=attempts,
            delay_minutes=self.settings["retry_delay_minutes"],
        )
        if next_attempt is None:
            return False
        logger.log(
            logging.DEBUG if self.checked_often else logging.INFO,
            "%s will be tried again at %s",
            self.group["name"],
            datetime.fromtimestamp(next_attempt).strftime("%Y-%m-%d %H:%M:%S"),
        )
        group = self.database.get_group(self.group_id)
        return group is not None and group["consecutive_failures"] <= attempts


def run_saved_group(
    database: Database,
    group_id: int,
    *,
    trigger_type: str,
    confirm_deletions: bool,
    reviewed: bool | None = None,
    attempt: int = 1,
    wait_for_lock: bool = False,
    provider: ShadowProvider | None = None,
) -> RunResult:
    """Run a saved group.

    ``reviewed`` means a person just looked at the planned deletions, so the limits
    that protect unattended runs do not apply. Manual runs count as reviewed unless
    stated otherwise.
    """

    group = database.get_group(group_id)
    if group is None:
        raise SyncError("Synchronization group was not found.")

    group_lock = _lock_for_group(group_id)
    if not group_lock.acquire(blocking=wait_for_lock):
        raise GroupBusyError("This group is already synchronizing.")
    token = CancelToken()
    with _registry_guard:
        _active_runs[group_id] = token
    try:
        return _GroupRun(
            database,
            group,
            trigger_type=trigger_type,
            confirm_deletions=confirm_deletions,
            reviewed=trigger_type == "manual" if reviewed is None else reviewed,
            attempt=attempt,
            cancel=token,
            provider=provider or WindowsShadowProvider(),
        ).execute()
    finally:
        with _registry_guard:
            _active_runs.pop(group_id, None)
        group_lock.release()
