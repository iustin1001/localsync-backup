"""Planning and execution services for persisted multi-path groups."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

from .database import Database
from .notifications import queue_sync_notification
from .progress import progress_tracker
from .sync_engine import (
    SyncError,
    SyncPlan,
    execute_plan,
    normalize_group_roots,
    plan_multi_way,
    plan_one_to_many,
    snapshot,
)
from .sftp_sync import parse_sftp_uri, plan_sftp_one_way, plan_sftp_to_many


class GroupBusyError(SyncError):
    """Raised when the same group is already synchronizing."""


_registry_guard = threading.Lock()
_group_locks: dict[int, threading.Lock] = {}


def _lock_for_group(group_id: int) -> threading.Lock:
    with _registry_guard:
        return _group_locks.setdefault(group_id, threading.Lock())


def _completed_summary(
    operations: list[dict[str, Any]], conflict_count: int = 0
) -> dict[str, int]:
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
    group: dict[str, Any], *, deadline: float | None = None
) -> tuple[list[Path], list[Path], SyncPlan]:
    roots_a, roots_b = normalize_group_roots(group["paths_a"], group["paths_b"])
    mode = group["mode"]
    if mode == "a_to_b":
        if len(roots_a) != 1:
            raise SyncError("A → B groups require exactly one Directory A source.")
        plan = plan_one_to_many(
            roots_a[0],
            roots_b,
            delete_extras=group["delete_extras"],
            exclusions=group["exclusions"],
            deadline=deadline,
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
        )
    elif mode == "two_way":
        plan = plan_multi_way(
            roots_a,
            roots_b,
            conflict_policy=group["conflict_policy"],
            exclusions=group["exclusions"],
            deadline=deadline,
        )
    else:
        raise SyncError(f"Unsupported synchronization mode: {mode}")
    return roots_a, roots_b, plan


def build_group_plan(
    group: dict[str, Any], *, database: Database | None = None, deadline: float | None = None
) -> tuple[list[Path], list[Path | str], SyncPlan]:
    """Build a local plan plus any pinned-host-key SFTP destinations."""

    remote_a = [value for value in group["paths_a"] if parse_sftp_uri(value)]
    remote_b = [value for value in group["paths_b"] if parse_sftp_uri(value)]
    if not remote_a and not remote_b:
        return _build_local_group_plan(group, deadline=deadline)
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
    plan = (
        plan_one_to_many(
            roots_a[0],
            local_roots_b,
            delete_extras=group["delete_extras"],
            exclusions=group["exclusions"],
            deadline=deadline,
        )
        if local_roots_b
        else SyncPlan()
    )
    if database is None:
        raise SyncError("The SFTP endpoint database is unavailable.")
    source_state = snapshot(roots_a[0], group["exclusions"], deadline=deadline)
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


def run_saved_group(
    database: Database,
    group_id: int,
    *,
    trigger_type: str,
    confirm_deletions: bool,
    wait_for_lock: bool = False,
) -> tuple[dict[str, Any], list[Path], list[Path], SyncPlan, list[str]]:
    group = database.get_group(group_id)
    if group is None:
        raise SyncError("Synchronization group was not found.")

    group_lock = _lock_for_group(group_id)
    if not group_lock.acquire(blocking=wait_for_lock):
        raise GroupBusyError("This group is already synchronizing.")

    run_id = database.start_run(group_id, group["name"], trigger_type)
    progress_tracker.start(group_id, run_id, trigger_type)
    plan: SyncPlan | None = None
    completed_operations: list[dict[str, Any]] = []
    try:
        roots_a, roots_b, plan = build_group_plan(group, database=database)
        progress_tracker.plan_ready(group_id, len(plan.operations))
        has_deletions = any(operation.action.startswith("delete_") for operation in plan.operations)
        if has_deletions and not confirm_deletions:
            raise SyncError("Deletion confirmation is required before mirror operations can run.")
        def record_progress(index: int, total: int, operation) -> None:
            operation_data = operation.to_dict()
            completed_operations.append(operation_data)
            progress_tracker.advance(group_id, index, total, operation_data)

        warnings = execute_plan(
            plan,
            progress=record_progress,
            operation_started=lambda index, total, operation: progress_tracker.operation_started(
                group_id, index, total, operation.to_dict()
            ),
        )
        messages = list(warnings)
        if plan.conflicts:
            messages.append(f"{len(plan.conflicts)} unresolved conflict(s) were skipped.")
        transient_only = warnings and all(
            warning.startswith("Transient source was unavailable") for warning in warnings
        )
        if not completed_operations and not plan.conflicts and (not warnings or transient_only):
            # Frequent monitoring checks should not fill history with successful
            # no-op runs. A source that disappears between scan and copy is also
            # retried silently on the next monitoring cycle.
            database.delete_run(run_id)
            progress_tracker.finish(group_id, "no_change", "No changes were required.")
            return group, roots_a, roots_b, plan, warnings
        status = "warning" if messages else "success"
        summary = _completed_summary(completed_operations, len(plan.conflicts))
        database.finish_run(
            run_id,
            status,
            summary=summary,
            message=" ".join(messages) if messages else None,
            operations=completed_operations,
            conflicts=[conflict.to_dict() for conflict in plan.conflicts],
            warnings=warnings,
        )
        progress_tracker.finish(
            group_id,
            status,
            " ".join(messages) if messages else "Synchronization completed.",
        )
        queue_sync_notification(
            database,
            group_name=group["name"],
            status=status,
            trigger_type=trigger_type,
            summary=summary,
            message=" ".join(messages) if messages else None,
        )
        return group, roots_a, roots_b, plan, warnings
    except Exception as exc:
        summary = _completed_summary(
            completed_operations, len(plan.conflicts) if plan else 0
        )
        database.finish_run(
            run_id,
            "failed",
            summary=summary,
            message=str(exc),
            operations=completed_operations,
            conflicts=[conflict.to_dict() for conflict in plan.conflicts] if plan else [],
        )
        progress_tracker.finish(group_id, "failed", str(exc))
        queue_sync_notification(
            database,
            group_name=group["name"],
            status="failed",
            trigger_type=trigger_type,
            summary=summary,
            message=str(exc),
        )
        raise
    finally:
        group_lock.release()
