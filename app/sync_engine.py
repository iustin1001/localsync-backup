"""Safe, state-free directory synchronization primitives.

The engine deliberately does not follow symbolic links. One-way synchronization
treats the selected source as authoritative. Two-way synchronization preserves
files unique to either side and resolves differing files using an explicit
conflict policy.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from fnmatch import fnmatchcase
from functools import lru_cache
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import time
from typing import Callable, Literal
from uuid import uuid4


Action = Literal["copy", "mkdir", "delete_file", "delete_dir"]
TransportType = Literal["local", "sftp"]
ConflictPolicy = Literal["newer", "a_wins", "b_wins"]
MAX_EXACT_HASH_BYTES = 64 * 1024 * 1024


class SyncError(Exception):
    """An expected validation or synchronization error."""


@dataclass(frozen=True)
class FileInfo:
    path: Path
    size: int
    mtime_ns: int
    ctime_ns: int


@dataclass
class DirectorySnapshot:
    files: dict[str, FileInfo] = field(default_factory=dict)
    directories: set[str] = field(default_factory=set)


@dataclass(frozen=True)
class SyncOperation:
    action: Action
    relative_path: str
    source: str | None = None
    destination: str | None = None
    size: int = 0
    reason: str = ""
    transport: TransportType = "local"
    target_id: int | None = None
    remote_path: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class SyncConflict:
    relative_path: str
    path_a: str
    path_b: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class SyncPlan:
    operations: list[SyncOperation] = field(default_factory=list)
    conflicts: list[SyncConflict] = field(default_factory=list)
    remote_contexts: dict[int, dict[str, object]] = field(default_factory=dict, repr=False)

    def extend(self, other: "SyncPlan") -> None:
        self.operations.extend(other.operations)
        self.conflicts.extend(other.conflicts)
        self.remote_contexts.update(other.remote_contexts)

    @property
    def summary(self) -> dict[str, int]:
        return {
            "total": len(self.operations),
            "copies": sum(op.action == "copy" for op in self.operations),
            "directories_created": sum(op.action == "mkdir" for op in self.operations),
            "files_deleted": sum(op.action == "delete_file" for op in self.operations),
            "directories_deleted": sum(op.action == "delete_dir" for op in self.operations),
            "bytes_to_copy": sum(op.size for op in self.operations if op.action == "copy"),
            "conflicts": len(self.conflicts),
        }


def normalize_roots(directory_a: str | Path, directory_b: str | Path) -> tuple[Path, Path]:
    """Resolve and validate two existing, distinct, non-nested directories."""

    root_a = Path(directory_a).expanduser().resolve()
    root_b = Path(directory_b).expanduser().resolve()

    for label, root in (("Directory A", root_a), ("Directory B", root_b)):
        if not root.exists():
            raise SyncError(f"{label} does not exist: {root}")
        if not root.is_dir():
            raise SyncError(f"{label} is not a directory: {root}")

    if root_a == root_b:
        raise SyncError("Directory A and Directory B must be different.")
    if _is_relative_to(root_a, root_b) or _is_relative_to(root_b, root_a):
        raise SyncError("The directories cannot be inside one another.")
    return root_a, root_b


def normalize_group_roots(
    directories_a: list[str | Path], directories_b: list[str | Path]
) -> tuple[list[Path], list[Path]]:
    """Validate all roots in a group and reject duplicates or nesting."""

    roots_a = [Path(value).expanduser().resolve() for value in directories_a]
    roots_b = [Path(value).expanduser().resolve() for value in directories_b]
    labelled = [(f"Directory A{index + 1}", root) for index, root in enumerate(roots_a)]
    labelled += [(f"Directory B{index + 1}", root) for index, root in enumerate(roots_b)]

    for label, root in labelled:
        if not root.exists():
            raise SyncError(f"{label} does not exist: {root}")
        if not root.is_dir():
            raise SyncError(f"{label} is not a directory: {root}")

    all_roots = [root for _, root in labelled]
    if len(set(all_roots)) != len(all_roots):
        raise SyncError("A directory can appear only once within a group.")
    for index, root in enumerate(all_roots):
        for other in all_roots[index + 1 :]:
            if _is_relative_to(root, other) or _is_relative_to(other, root):
                raise SyncError(f"Grouped directories cannot be inside one another: {root} and {other}")
    return roots_a, roots_b


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _matches_exclusion(relative_path: str, patterns: list[str]) -> bool:
    relative_path = relative_path.replace("\\", "/")
    pure_path = PurePosixPath(relative_path)
    parts = pure_path.parts
    for raw_pattern in patterns:
        pattern = raw_pattern.strip().replace("\\", "/").strip("/")
        if not pattern:
            continue
        if fnmatchcase(relative_path, pattern) or fnmatchcase(pure_path.name, pattern):
            return True
        # A simple directory name such as ".git" excludes it at any depth.
        if "/" not in pattern and any(fnmatchcase(part, pattern) for part in parts):
            return True
        if pattern.endswith("/**") and fnmatchcase(relative_path, pattern[:-3] + "*"):
            return True
    return False


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() > deadline:
        raise SyncError(
            "Preview reached its time limit. Exclude very large folders or increase "
            "the preview timeout in the admin panel."
        )


def snapshot(
    root: Path,
    exclusions: list[str] | None = None,
    *,
    deadline: float | None = None,
) -> DirectorySnapshot:
    exclusions = exclusions or []
    result = DirectorySnapshot()

    def on_walk_error(error: OSError) -> None:
        raise SyncError(f"Cannot read {error.filename}: {error.strerror}")

    for current, directory_names, file_names in os.walk(root, followlinks=False, onerror=on_walk_error):
        _check_deadline(deadline)
        current_path = Path(current)

        kept_directories: list[str] = []
        for name in directory_names:
            absolute = current_path / name
            relative = absolute.relative_to(root).as_posix()
            if _is_link_like(absolute) or _matches_exclusion(relative, exclusions):
                continue
            kept_directories.append(name)
            result.directories.add(relative)
        directory_names[:] = kept_directories

        for name in file_names:
            _check_deadline(deadline)
            absolute = current_path / name
            relative = absolute.relative_to(root).as_posix()
            if _is_link_like(absolute) or _matches_exclusion(relative, exclusions):
                continue
            try:
                stat = absolute.stat()
            except OSError as exc:
                raise SyncError(f"Cannot inspect {absolute}: {exc}") from exc
            result.files[relative] = FileInfo(
                absolute,
                stat.st_size,
                stat.st_mtime_ns,
                stat.st_ctime_ns,
            )
    return result


@lru_cache(maxsize=8192)
def _hash_file_cached(path_text: str, size: int, mtime_ns: int, ctime_ns: int) -> bytes:
    """Hash a file, caching only while all readily available stat values match."""

    path = Path(path_text)
    digest = hashlib.blake2b(digest_size=20)
    try:
        with path.open("rb") as file_handle:
            for chunk in iter(lambda: file_handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise SyncError(f"Cannot read {path}: {exc}") from exc
    return digest.digest()


def _hash_file(file_info: FileInfo) -> bytes:
    return _hash_file_cached(
        str(file_info.path),
        file_info.size,
        file_info.mtime_ns,
        file_info.ctime_ns,
    )


def _same_content(left: FileInfo, right: FileInfo) -> bool:
    if left.size != right.size:
        return False
    # Full hashing of virtual disks, archives, and other huge files can make a
    # preview appear stuck for minutes. For large files, size + nanosecond mtime
    # is the standard fast-sync comparison. Smaller files retain exact hashing.
    if left.size > MAX_EXACT_HASH_BYTES:
        return left.mtime_ns == right.mtime_ns
    # Timestamps are not proof of equality: copy tools often preserve them and
    # many filesystems have coarse timestamp resolution.
    return _hash_file(left) == _hash_file(right)


def _is_link_like(path: Path) -> bool:
    """Return whether a path is a symlink or, on Windows, a junction."""

    return path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction())


def _ensure_no_linked_parent(path: Path) -> None:
    """Prevent a changed filesystem from redirecting an operation elsewhere."""

    for parent in path.parents:
        if _is_link_like(parent):
            raise SyncError(f"Operation would pass through a symbolic link or junction: {parent}")


def _ensure_compatible_types(
    left: DirectorySnapshot,
    right: DirectorySnapshot,
    left_root: Path,
    right_root: Path,
) -> None:
    mismatches = (set(left.files) & right.directories) | (left.directories & set(right.files))
    if mismatches:
        relative = sorted(mismatches)[0]
        raise SyncError(
            f"File/folder type conflict at '{relative}' between {left_root} and {right_root}. "
            "Rename or remove one of the conflicting items first."
        )


def _copy_operation(source: FileInfo, destination: Path, relative: str, reason: str) -> SyncOperation:
    return SyncOperation(
        action="copy",
        relative_path=relative,
        source=str(source.path),
        destination=str(destination),
        size=source.size,
        reason=reason,
    )


def plan_one_way(
    source_root: Path,
    destination_root: Path,
    *,
    delete_extras: bool = False,
    exclusions: list[str] | None = None,
    deadline: float | None = None,
    _source_snapshot: DirectorySnapshot | None = None,
) -> SyncPlan:
    source = _source_snapshot or snapshot(source_root, exclusions, deadline=deadline)
    destination = snapshot(destination_root, exclusions, deadline=deadline)
    _ensure_compatible_types(source, destination, source_root, destination_root)
    plan = SyncPlan()

    for relative in sorted(source.directories - destination.directories):
        plan.operations.append(
            SyncOperation("mkdir", relative, destination=str(destination_root / relative), reason="missing directory")
        )

    for relative, source_file in sorted(source.files.items()):
        destination_file = destination.files.get(relative)
        if destination_file is None:
            plan.operations.append(
                _copy_operation(source_file, destination_root / relative, relative, "new file")
            )
        elif not _same_content(source_file, destination_file):
            plan.operations.append(
                _copy_operation(source_file, destination_file.path, relative, "content differs")
            )

    if delete_extras:
        for relative in sorted(set(destination.files) - set(source.files)):
            plan.operations.append(
                SyncOperation(
                    "delete_file",
                    relative,
                    destination=str(destination.files[relative].path),
                    size=destination.files[relative].size,
                    reason="not present in source",
                )
            )
        # Deepest first so every directory is empty before its parent is removed.
        extra_directories = destination.directories - source.directories
        for relative in sorted(extra_directories, key=lambda value: (-value.count("/"), value)):
            plan.operations.append(
                SyncOperation(
                    "delete_dir",
                    relative,
                    destination=str(destination_root / relative),
                    reason="not present in source",
                )
            )
    return plan


def plan_two_way(
    root_a: Path,
    root_b: Path,
    *,
    conflict_policy: ConflictPolicy = "newer",
    exclusions: list[str] | None = None,
    deadline: float | None = None,
) -> SyncPlan:
    side_a = snapshot(root_a, exclusions, deadline=deadline)
    side_b = snapshot(root_b, exclusions, deadline=deadline)
    _ensure_compatible_types(side_a, side_b, root_a, root_b)
    plan = SyncPlan()

    for relative in sorted(side_a.directories - side_b.directories):
        plan.operations.append(
            SyncOperation("mkdir", relative, destination=str(root_b / relative), reason="only in A")
        )
    for relative in sorted(side_b.directories - side_a.directories):
        plan.operations.append(
            SyncOperation("mkdir", relative, destination=str(root_a / relative), reason="only in B")
        )

    all_files = sorted(set(side_a.files) | set(side_b.files))
    for relative in all_files:
        file_a = side_a.files.get(relative)
        file_b = side_b.files.get(relative)
        if file_a is None and file_b is not None:
            plan.operations.append(_copy_operation(file_b, root_a / relative, relative, "only in B"))
            continue
        if file_b is None and file_a is not None:
            plan.operations.append(_copy_operation(file_a, root_b / relative, relative, "only in A"))
            continue
        assert file_a is not None and file_b is not None
        if _same_content(file_a, file_b):
            continue

        if conflict_policy == "a_wins":
            plan.operations.append(_copy_operation(file_a, file_b.path, relative, "A wins"))
        elif conflict_policy == "b_wins":
            plan.operations.append(_copy_operation(file_b, file_a.path, relative, "B wins"))
        elif file_a.mtime_ns > file_b.mtime_ns:
            plan.operations.append(_copy_operation(file_a, file_b.path, relative, "A is newer"))
        elif file_b.mtime_ns > file_a.mtime_ns:
            plan.operations.append(_copy_operation(file_b, file_a.path, relative, "B is newer"))
        else:
            plan.conflicts.append(
                SyncConflict(
                    relative,
                    str(file_a.path),
                    str(file_b.path),
                    "Different content has the same modification time",
                )
            )
    return plan


def plan_one_to_many(
    source_root: Path,
    destination_roots: list[Path],
    *,
    delete_extras: bool = False,
    exclusions: list[str] | None = None,
    deadline: float | None = None,
) -> SyncPlan:
    """Build a single plan that copies one authoritative root to many roots."""

    combined = SyncPlan()
    # Scanning a large source once per destination made one-to-many previews
    # unnecessarily expensive. Reuse one immutable snapshot for every target.
    source_snapshot = snapshot(source_root, exclusions, deadline=deadline)
    for destination_root in destination_roots:
        combined.extend(
            plan_one_way(
                source_root,
                destination_root,
                delete_extras=delete_extras,
                exclusions=exclusions,
                deadline=deadline,
                _source_snapshot=source_snapshot,
            )
        )
    return combined


def plan_multi_way(
    roots_a: list[Path],
    roots_b: list[Path],
    *,
    conflict_policy: ConflictPolicy = "newer",
    exclusions: list[str] | None = None,
    deadline: float | None = None,
) -> SyncPlan:
    """Converge multiple roots, preserving unique files and choosing one winner.

    With ``a_wins`` or ``b_wins``, that side is preferred when it contains the
    path. If several roots on the preferred side have equally-new but different
    contents, the path remains an explicit conflict instead of choosing silently.
    """

    labelled_roots = [("A", root) for root in roots_a] + [("B", root) for root in roots_b]
    snapshots = {
        root: snapshot(root, exclusions, deadline=deadline) for _, root in labelled_roots
    }
    for index, (_, root) in enumerate(labelled_roots):
        for _, other in labelled_roots[index + 1 :]:
            _ensure_compatible_types(snapshots[root], snapshots[other], root, other)

    plan = SyncPlan()
    all_directories: set[str] = set()
    all_files: set[str] = set()
    for directory_snapshot in snapshots.values():
        all_directories.update(directory_snapshot.directories)
        all_files.update(directory_snapshot.files)

    for relative in sorted(all_directories):
        _check_deadline(deadline)
        for _, root in labelled_roots:
            if relative not in snapshots[root].directories:
                plan.operations.append(
                    SyncOperation(
                        "mkdir",
                        relative,
                        destination=str(root / relative),
                        reason="missing from this group path",
                    )
                )

    for relative in sorted(all_files):
        _check_deadline(deadline)
        candidates: list[tuple[str, Path, FileInfo]] = []
        for side, root in labelled_roots:
            file_info = snapshots[root].files.get(relative)
            if file_info is not None:
                candidates.append((side, root, file_info))

        preferred = candidates
        if conflict_policy == "a_wins":
            preferred = [candidate for candidate in candidates if candidate[0] == "A"] or candidates
        elif conflict_policy == "b_wins":
            preferred = [candidate for candidate in candidates if candidate[0] == "B"] or candidates

        newest_time = max(candidate[2].mtime_ns for candidate in preferred)
        newest = [candidate for candidate in preferred if candidate[2].mtime_ns == newest_time]
        winner = newest[0]
        if any(not _same_content(winner[2], candidate[2]) for candidate in newest[1:]):
            plan.conflicts.append(
                SyncConflict(
                    relative,
                    str(winner[2].path),
                    str(newest[1][2].path),
                    "Several candidate files have different content and the same modification time",
                )
            )
            continue

        reason = (
            f"Directory {winner[0]} wins"
            if conflict_policy in {"a_wins", "b_wins"}
            else "newest copy in group"
        )
        for _, root in labelled_roots:
            current = snapshots[root].files.get(relative)
            if current is None or not _same_content(winner[2], current):
                plan.operations.append(_copy_operation(winner[2], root / relative, relative, reason))
    return plan


def execute_plan(
    plan: SyncPlan,
    *,
    progress: Callable[[int, int, SyncOperation], None] | None = None,
    operation_started: Callable[[int, int, SyncOperation], None] | None = None,
) -> list[str]:
    """Execute a plan and return non-fatal warnings.

    Copies are written to a temporary sibling and atomically moved into place,
    avoiding a half-written destination file if copying fails.
    """

    warnings: list[str] = []
    total = len(plan.operations)
    remote_pool = None
    try:
        for index, operation in enumerate(plan.operations, start=1):
            operation_completed = True
            if operation_started:
                operation_started(index, total, operation)
            if operation.transport == "sftp":
                if remote_pool is None:
                    from .sftp_sync import SFTPExecutionPool

                    remote_pool = SFTPExecutionPool(plan.remote_contexts)
                operation_completed, remote_warnings = remote_pool.execute(operation)
                warnings.extend(remote_warnings)
                if progress and operation_completed:
                    progress(index, total, operation)
                continue

            destination = Path(operation.destination) if operation.destination else None
            try:
                if destination is not None:
                    _ensure_no_linked_parent(destination)
                if operation.action == "mkdir":
                    assert destination is not None
                    already_existed = destination.exists()
                    destination.mkdir(parents=True, exist_ok=True)
                    operation_completed = not already_existed
                elif operation.action == "copy":
                    assert operation.source is not None and destination is not None
                    source = Path(operation.source)
                    _ensure_no_linked_parent(source)
                    if not source.is_file() or _is_link_like(source):
                        warnings.append(
                            f"Transient source was unavailable and will be retried: {source}"
                        )
                        operation_completed = False
                    else:
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        temporary = destination.with_name(
                            f".{destination.name}.localsync-{uuid4().hex}.tmp"
                        )
                        try:
                            shutil.copy2(source, temporary)
                            os.replace(temporary, destination)
                        finally:
                            if temporary.exists():
                                temporary.unlink()
                elif operation.action == "delete_file":
                    assert destination is not None
                    if _is_link_like(destination):
                        warnings.append(f"Skipped symbolic link: {destination}")
                        operation_completed = False
                    elif destination.exists():
                        destination.unlink()
                    else:
                        operation_completed = False
                elif operation.action == "delete_dir":
                    assert destination is not None
                    if _is_link_like(destination):
                        warnings.append(f"Skipped symbolic link: {destination}")
                        operation_completed = False
                    elif destination.exists():
                        try:
                            destination.rmdir()
                        except OSError:
                            warnings.append(f"Directory was not empty and was kept: {destination}")
                            operation_completed = False
                    else:
                        operation_completed = False
            except SyncError:
                raise
            except OSError as exc:
                raise SyncError(
                    f"Failed to {operation.action} '{operation.relative_path}': {exc}"
                ) from exc
            if progress and operation_completed:
                progress(index, total, operation)
        return warnings
    finally:
        if remote_pool is not None:
            remote_pool.close()
