"""Directory scanning and synchronization planning.

The planner deliberately does not follow symbolic links. One-way synchronization
treats the selected source as authoritative. Two-way synchronization preserves
files unique to either side and resolves differing files using an explicit
conflict policy.

A plan never contains a change for something that could not be read. In
particular, an unreadable source folder is reported as a problem and everything
below it is left alone in the backup, because "could not look" must never be
mistaken for "was deleted".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from functools import lru_cache
import os
from pathlib import Path, PurePosixPath
import stat as stat_module
import time
from typing import Callable, Iterable, Literal

from . import file_ops
from .errors import CancelToken, SafetyStop, SyncCancelled, SyncError
from .windows_shell import is_elevated


__all__ = [
    "Action",
    "CancelToken",
    "ConflictPolicy",
    "DirectorySnapshot",
    "FileInfo",
    "SafetyStop",
    "SyncCancelled",
    "SyncConflict",
    "SyncError",
    "SyncFailure",
    "SyncOperation",
    "SyncPlan",
    "execute_plan",
    "normalize_group_roots",
    "normalize_roots",
    "plan_multi_way",
    "plan_one_to_many",
    "plan_one_way",
    "plan_two_way",
    "snapshot",
]

Action = Literal["copy", "mkdir", "delete_file", "delete_dir"]
TransportType = Literal["local", "sftp"]
ConflictPolicy = Literal["newer", "a_wins", "b_wins"]
Reader = Callable[[Path], str]
MAX_EXACT_HASH_BYTES = 64 * 1024 * 1024
# Items the operating system keeps at the top of every drive. They matter when a group
# uses a whole drive: they cannot be read, and a mirror must never try to delete them.
DRIVE_SYSTEM_NAMES = {
    "$recycle.bin",
    "system volume information",
    "recovery",
    "pagefile.sys",
    "hiberfil.sys",
    "swapfile.sys",
    "dumpstack.log",
    "dumpstack.log.tmp",
    "lost+found",
}


@dataclass(frozen=True)
class SyncFailure:
    """One item that could not be processed, explained for a person."""

    relative_path: str
    action: str
    category: str
    message: str
    path: str | None = None
    size: int = 0
    locked_by: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "relative_path": self.relative_path,
            "action": self.action,
            "category": self.category,
            "message": self.message,
            "path": self.path,
            "size": self.size,
            "locked_by": list(self.locked_by),
        }


@dataclass(frozen=True)
class FileInfo:
    path: Path
    size: int
    mtime_ns: int
    ctime_ns: int
    # Where the contents are read from when a snapshot stands in for the live file.
    read_path: str | None = None


@dataclass
class DirectorySnapshot:
    files: dict[str, FileInfo] = field(default_factory=dict)
    directories: set[str] = field(default_factory=set)
    problems: list[SyncFailure] = field(default_factory=list)
    leftovers: list[str] = field(default_factory=list)
    # Folders that hold something this scan skipped, so a mirror cannot empty them.
    occupied: set[str] = field(default_factory=set)

    @property
    def is_empty(self) -> bool:
        return not self.files and not self.directories and not self.problems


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
    # The group path this operation changes. Used to keep destinations independent.
    destination_root: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "relative_path": self.relative_path,
            "source": self.source,
            "destination": self.destination,
            "size": self.size,
            "reason": self.reason,
            "transport": self.transport,
            "target_id": self.target_id,
            "remote_path": self.remote_path,
        }

    @property
    def root_key(self) -> str:
        return self.destination_root or f"sftp:{self.target_id}"


@dataclass(frozen=True)
class SyncConflict:
    relative_path: str
    path_a: str
    path_b: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "relative_path": self.relative_path,
            "path_a": self.path_a,
            "path_b": self.path_b,
            "reason": self.reason,
        }


@dataclass
class SyncPlan:
    operations: list[SyncOperation] = field(default_factory=list)
    conflicts: list[SyncConflict] = field(default_factory=list)
    remote_contexts: dict[int, dict[str, object]] = field(default_factory=dict, repr=False)
    problems: list[SyncFailure] = field(default_factory=list)
    # How many files each destination held before the run, to judge mass deletions.
    destination_files: dict[str, int] = field(default_factory=dict)
    source_is_empty: bool = False
    leftovers: list[str] = field(default_factory=list)

    def extend(self, other: "SyncPlan") -> None:
        self.operations.extend(other.operations)
        self.conflicts.extend(other.conflicts)
        self.remote_contexts.update(other.remote_contexts)
        # One-to-many plans share a source, so its problems would otherwise repeat.
        known = {(problem.path, problem.relative_path) for problem in self.problems}
        self.problems.extend(
            problem
            for problem in other.problems
            if (problem.path, problem.relative_path) not in known
        )
        self.destination_files.update(other.destination_files)
        self.source_is_empty = self.source_is_empty or other.source_is_empty
        self.leftovers.extend(other.leftovers)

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
            "failures": len(self.problems),
        }


# --------------------------------------------------------------------------- group paths


def normalize_roots(directory_a: str | Path, directory_b: str | Path) -> tuple[Path, Path]:
    """Resolve and validate two existing, distinct, non-nested directories."""

    root_a = Path(directory_a).expanduser().resolve()
    root_b = Path(directory_b).expanduser().resolve()

    for label, root in (("Directory A", root_a), ("Directory B", root_b)):
        _require_directory(label, root)

    if root_a == root_b:
        raise SyncError("Directory A and Directory B must be different.")
    if _is_relative_to(root_a, root_b) or _is_relative_to(root_b, root_a):
        raise SyncError("The directories cannot be inside one another.")
    return root_a, root_b


def _require_directory(label: str, root: Path) -> None:
    try:
        is_directory = root.is_dir()
        exists = is_directory or root.exists()
    except OSError as exc:
        raise SyncError(f"{label} cannot be accessed: {root} ({exc.strerror or exc})") from exc
    if not exists:
        raise SyncError(f"{label} does not exist: {root}")
    if not is_directory:
        raise SyncError(f"{label} is not a directory: {root}")


def normalize_group_roots(
    directories_a: list[str | Path],
    directories_b: list[str | Path],
    *,
    optional_side: Literal["A", "B"] | None = None,
) -> tuple[list[Path], list[Path]]:
    """Validate all roots in a group and reject duplicates or nesting.

    Paths on ``optional_side`` may be missing, so that one disconnected backup
    drive does not prevent the other destinations of a group from being updated.
    """

    roots_a = [Path(value).expanduser().resolve() for value in directories_a]
    roots_b = [Path(value).expanduser().resolve() for value in directories_b]
    labelled = [("A", f"Directory A{index + 1}", root) for index, root in enumerate(roots_a)]
    labelled += [("B", f"Directory B{index + 1}", root) for index, root in enumerate(roots_b)]

    for side, label, root in labelled:
        if side != optional_side:
            _require_directory(label, root)

    all_roots = [root for _, _, root in labelled]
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


# --------------------------------------------------------------------------- scanning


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


def administrator_hint() -> str:
    """Explain the usual reason for denied access when LocalSync lacks privileges."""

    if os.name == "nt" and not is_elevated():
        return (
            " LocalSync is not running as administrator. Run "
            r"install\windows\LocalSync_enable.bat to start it with the required rights."
        )
    return ""


def _scan_problem(root: Path, relative: str, exc: OSError, kind: str) -> SyncFailure:
    category = file_ops.classify_os_error(exc)
    detail = exc.strerror or str(exc)
    hint = administrator_hint() if category == "access_denied" else ""
    return SyncFailure(
        relative_path=relative,
        action="scan",
        category=category,
        message=f"This {kind} could not be read and was left unchanged: {detail}.{hint}",
        path=str(root / relative),
    )


def snapshot(
    root: Path,
    exclusions: list[str] | None = None,
    *,
    deadline: float | None = None,
    reader: Reader | None = None,
    cancel: CancelToken | None = None,
) -> DirectorySnapshot:
    """List a folder tree. Unreadable items are reported instead of ending the scan."""

    exclusions = exclusions or []
    result = DirectorySnapshot()
    is_drive = os.path.ismount(root)
    base = reader(root) if reader else os.fspath(root)
    pending: list[tuple[str, str]] = [("", base)]

    while pending:
        _check_deadline(deadline)
        if cancel is not None:
            cancel.raise_if_cancelled()
        relative_parent, current = pending.pop()
        try:
            with os.scandir(file_ops.extended_path(current)) as iterator:
                entries = list(iterator)
        except OSError as exc:
            if not relative_parent:
                hint = (
                    administrator_hint()
                    if file_ops.classify_os_error(exc) == "access_denied"
                    else ""
                )
                raise SyncError(f"Cannot read {root}: {exc.strerror or exc}.{hint}") from exc
            if not isinstance(exc, FileNotFoundError):
                result.problems.append(_scan_problem(root, relative_parent, exc, "folder"))
            continue

        for entry in entries:
            _check_deadline(deadline)
            relative = f"{relative_parent}/{entry.name}" if relative_parent else entry.name
            if file_ops.is_internal_name(entry.name):
                if entry.name != file_ops.VERSIONS_DIRECTORY:
                    result.leftovers.append(str(root / relative))
                continue
            if is_drive and not relative_parent and entry.name.casefold() in DRIVE_SYSTEM_NAMES:
                continue
            if _matches_exclusion(relative, exclusions):
                result.occupied.add(relative_parent)
                continue
            location = os.path.join(current, entry.name)
            try:
                # A full stat, because Windows directory listings report outdated sizes
                # and times for files that a running program still has open.
                details = os.lstat(file_ops.extended_path(location))
                if file_ops.is_link_stat(details):
                    result.occupied.add(relative_parent)
                    continue
                if stat_module.S_ISDIR(details.st_mode):
                    result.directories.add(relative)
                    pending.append((relative, location))
                    continue
                if not stat_module.S_ISREG(details.st_mode):
                    result.occupied.add(relative_parent)
                    continue
            except FileNotFoundError:
                continue
            except OSError as exc:
                result.problems.append(_scan_problem(root, relative, exc, "item"))
                continue
            path = root / relative
            result.files[relative] = FileInfo(
                path,
                details.st_size,
                details.st_mtime_ns,
                details.st_ctime_ns,
                location if reader else None,
            )
    return result


# --------------------------------------------------------------------------- comparing files


@lru_cache(maxsize=131072)
def _hash_file_cached(path_text: str, size: int, mtime_ns: int, ctime_ns: int) -> bytes:
    """Hash a file, caching only while all readily available stat values match."""

    return file_ops.hash_file(path_text)


def _hash_file(file_info: FileInfo) -> bytes:
    return _hash_file_cached(
        file_info.read_path or str(file_info.path),
        file_info.size,
        file_info.mtime_ns,
        file_info.ctime_ns,
    )


def _same_time(left_ns: int, right_ns: int) -> bool:
    """Compare timestamps the way the less precise of the two filesystems stores them."""

    difference = abs(left_ns - right_ns)
    if difference < 1_000:
        return True
    # FAT and exFAT drives round to 10 ms or 2 s. Without a tolerance every large
    # file on such a drive would be copied again on every run.
    coarse = left_ns % 10_000_000 == 0 or right_ns % 10_000_000 == 0
    return coarse and difference < 2_000_000_000


def _same_content(left: FileInfo, right: FileInfo) -> bool:
    if left.size != right.size:
        return False
    # Full hashing of virtual disks, archives, and other huge files can make a
    # preview appear stuck for minutes. For large files, size + nanosecond mtime
    # is the standard fast-sync comparison. Smaller files retain exact hashing.
    if left.size > MAX_EXACT_HASH_BYTES:
        return _same_time(left.mtime_ns, right.mtime_ns)
    # Timestamps are not proof of equality: copy tools often preserve them and
    # many filesystems have coarse timestamp resolution.
    try:
        return _hash_file(left) == _hash_file(right)
    except OSError:
        # A locked file cannot be hashed. The copy step has more ways to read it.
        return _same_time(left.mtime_ns, right.mtime_ns)


def _ensure_no_linked_parent(path: Path) -> None:
    """Prevent a changed filesystem from redirecting an operation elsewhere."""

    for parent in path.parents:
        if file_ops.is_link_like(parent):
            raise SyncError(f"Operation would pass through a symbolic link or junction: {parent}")


# --------------------------------------------------------------------------- planning

# Windows treats "Report.txt" and "report.txt" as one file. Comparing exact names
# would copy the renamed file and then delete it again as a destination-only item.
_key = os.path.normcase


@dataclass
class _Index:
    files: dict[str, tuple[str, FileInfo]]
    directories: dict[str, str]
    unreadable: set[str]

    @classmethod
    def of(cls, tree: DirectorySnapshot) -> "_Index":
        return cls(
            files={_key(relative): (relative, info) for relative, info in tree.files.items()},
            directories={_key(relative): relative for relative in tree.directories},
            unreadable={_key(problem.relative_path) for problem in tree.problems},
        )


def _is_below(key: str, prefixes: set[str]) -> bool:
    """Return whether a normalized path equals or lies below one of the prefixes."""

    if not prefixes:
        return False
    separator = _key("/")
    while key:
        if key in prefixes:
            return True
        key = key.rpartition(separator)[0]
    return False


def _type_conflicts(
    left: _Index, right: _Index, left_root: Path, right_root: Path
) -> tuple[list[SyncConflict], set[str]]:
    """Find names that are a file on one side and a folder on the other."""

    keys = (left.files.keys() & right.directories.keys()) | (
        left.directories.keys() & right.files.keys()
    )
    conflicts = []
    for key in sorted(keys):
        relative = left.files[key][0] if key in left.files else left.directories[key]
        conflicts.append(
            SyncConflict(
                relative,
                str(left_root / relative),
                str(right_root / relative),
                "One side has a file and the other a folder with this name. "
                "Rename or remove one of them.",
            )
        )
    return conflicts, set(keys)


def _copy_operation(
    source: FileInfo, destination: Path, relative: str, reason: str, root: Path
) -> SyncOperation:
    return SyncOperation(
        action="copy",
        relative_path=relative,
        source=str(source.path),
        destination=str(destination),
        size=source.size,
        reason=reason,
        destination_root=str(root),
    )


def _mkdir_operation(root: Path, relative: str, reason: str) -> SyncOperation:
    return SyncOperation(
        "mkdir",
        relative,
        destination=str(root / relative),
        reason=reason,
        destination_root=str(root),
    )


def plan_one_way(
    source_root: Path,
    destination_root: Path,
    *,
    delete_extras: bool = False,
    exclusions: list[str] | None = None,
    deadline: float | None = None,
    reader: Reader | None = None,
    cancel: CancelToken | None = None,
    _source_snapshot: DirectorySnapshot | None = None,
) -> SyncPlan:
    source = _source_snapshot or snapshot(
        source_root, exclusions, deadline=deadline, reader=reader, cancel=cancel
    )
    destination = snapshot(destination_root, exclusions, deadline=deadline, cancel=cancel)
    source_index = _Index.of(source)
    destination_index = _Index.of(destination)
    conflicts, conflicting = _type_conflicts(
        source_index, destination_index, source_root, destination_root
    )
    untouchable = source_index.unreadable | destination_index.unreadable | conflicting
    root_text = str(destination_root)
    plan = SyncPlan(
        conflicts=conflicts,
        problems=[*source.problems, *destination.problems],
        destination_files={root_text: len(destination.files)},
        source_is_empty=source.is_empty,
        leftovers=list(destination.leftovers),
    )

    for key, relative in sorted(source_index.directories.items(), key=lambda item: item[1]):
        if key not in destination_index.directories and not _is_below(key, untouchable):
            plan.operations.append(_mkdir_operation(destination_root, relative, "missing directory"))

    for key, (relative, source_file) in sorted(
        source_index.files.items(), key=lambda item: item[1][0]
    ):
        _check_deadline(deadline)
        if cancel is not None:
            cancel.raise_if_cancelled()
        if _is_below(key, untouchable):
            continue
        existing = destination_index.files.get(key)
        if existing is None:
            plan.operations.append(
                _copy_operation(
                    source_file, destination_root / relative, relative, "new file", destination_root
                )
            )
        elif not _same_content(source_file, existing[1]):
            plan.operations.append(
                _copy_operation(
                    source_file, existing[1].path, relative, "content differs", destination_root
                )
            )

    if delete_extras:
        for key in sorted(destination_index.files.keys() - source_index.files.keys()):
            if _is_below(key, untouchable):
                continue
            relative, extra = destination_index.files[key]
            plan.operations.append(
                SyncOperation(
                    "delete_file",
                    relative,
                    destination=str(extra.path),
                    size=extra.size,
                    reason="not present in source",
                    destination_root=root_text,
                )
            )
        # A folder with excluded or unreadable contents stays, and so do its parents.
        kept = {
            _key(str(parent))
            for relative in [*destination.occupied, *(p.relative_path for p in destination.problems)]
            for parent in (PurePosixPath(relative), *PurePosixPath(relative).parents)
        }
        # Deepest first so every directory is empty before its parent is removed.
        extra_directories = [
            relative
            for key, relative in destination_index.directories.items()
            if key not in source_index.directories
            and key not in kept
            and not _is_below(key, untouchable)
        ]
        for relative in sorted(extra_directories, key=lambda value: (-value.count("/"), value)):
            plan.operations.append(
                SyncOperation(
                    "delete_dir",
                    relative,
                    destination=str(destination_root / relative),
                    reason="not present in source",
                    destination_root=root_text,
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
    reader: Reader | None = None,
    cancel: CancelToken | None = None,
    source_snapshot: DirectorySnapshot | None = None,
) -> SyncPlan:
    """Build a single plan that copies one authoritative root to many roots."""

    combined = SyncPlan()
    # Scanning a large source once per destination made one-to-many previews
    # unnecessarily expensive. Reuse one immutable snapshot for every target.
    source_tree = source_snapshot or snapshot(
        source_root, exclusions, deadline=deadline, reader=reader, cancel=cancel
    )
    unreachable: list[SyncError] = []
    for index, destination_root in enumerate(destination_roots, start=1):
        try:
            _require_directory(f"Destination {index}", destination_root)
            plan = plan_one_way(
                source_root,
                destination_root,
                delete_extras=delete_extras,
                exclusions=exclusions,
                deadline=deadline,
                cancel=cancel,
                _source_snapshot=source_tree,
            )
        except SyncCancelled:
            raise
        except SyncError as exc:
            _check_deadline(deadline)
            unreachable.append(exc)
            combined.problems.append(
                SyncFailure(
                    relative_path=str(destination_root),
                    action="scan",
                    category="unavailable",
                    message=f"This destination could not be used. {exc}",
                    path=str(destination_root),
                )
            )
            continue
        combined.extend(plan)
    if unreachable and len(unreachable) == len(destination_roots):
        raise unreachable[0]
    return combined


def plan_two_way(
    root_a: Path,
    root_b: Path,
    *,
    conflict_policy: ConflictPolicy = "newer",
    exclusions: list[str] | None = None,
    deadline: float | None = None,
) -> SyncPlan:
    """Synchronize exactly two folders. Kept for the original two-path API."""

    reasons = {
        ("a_wins", "A"): "A wins",
        ("b_wins", "B"): "B wins",
        ("newer", "A"): "A is newer",
        ("newer", "B"): "B is newer",
    }
    plan = plan_multi_way(
        [root_a],
        [root_b],
        conflict_policy=conflict_policy,
        exclusions=exclusions,
        deadline=deadline,
        _describe=lambda side, unique: (
            f"only in {side}" if unique else reasons[(conflict_policy, side)]
        ),
    )
    return plan


def plan_multi_way(
    roots_a: list[Path],
    roots_b: list[Path],
    *,
    conflict_policy: ConflictPolicy = "newer",
    exclusions: list[str] | None = None,
    deadline: float | None = None,
    reader: Reader | None = None,
    cancel: CancelToken | None = None,
    _describe: Callable[[str, bool], str] | None = None,
) -> SyncPlan:
    """Converge multiple roots, preserving unique files and choosing one winner.

    With ``a_wins`` or ``b_wins``, that side is preferred when it contains the
    path. If several roots on the preferred side have equally-new but different
    contents, the path remains an explicit conflict instead of choosing silently.
    """

    labelled_roots = [("A", root) for root in roots_a] + [("B", root) for root in roots_b]
    trees = {
        root: snapshot(root, exclusions, deadline=deadline, reader=reader, cancel=cancel)
        for _, root in labelled_roots
    }
    indexes = {root: _Index.of(tree) for root, tree in trees.items()}
    plan = SyncPlan()
    untouchable: set[str] = set()
    for tree in trees.values():
        plan.problems.extend(tree.problems)
        plan.leftovers.extend(tree.leftovers)
    for index in indexes.values():
        # A folder that is unreadable in one place must not look like it is missing
        # there: copying into it could overwrite newer files nobody can see.
        untouchable |= index.unreadable
    for position, (_, root) in enumerate(labelled_roots):
        for _, other in labelled_roots[position + 1 :]:
            conflicts, conflicting = _type_conflicts(indexes[root], indexes[other], root, other)
            plan.conflicts.extend(
                conflict for conflict in conflicts if _key(conflict.relative_path) not in untouchable
            )
            untouchable |= conflicting

    all_directories: dict[str, str] = {}
    all_files: dict[str, str] = {}
    for index in indexes.values():
        for key, relative in index.directories.items():
            all_directories.setdefault(key, relative)
        for key, (relative, _) in index.files.items():
            all_files.setdefault(key, relative)

    for key, relative in sorted(all_directories.items(), key=lambda item: item[1]):
        _check_deadline(deadline)
        if _is_below(key, untouchable):
            continue
        for _, root in labelled_roots:
            if key not in indexes[root].directories:
                plan.operations.append(
                    _mkdir_operation(root, relative, "missing from this group path")
                )

    for key, relative in sorted(all_files.items(), key=lambda item: item[1]):
        _check_deadline(deadline)
        if cancel is not None:
            cancel.raise_if_cancelled()
        if _is_below(key, untouchable):
            continue
        candidates = [
            (side, root, indexes[root].files[key][1])
            for side, root in labelled_roots
            if key in indexes[root].files
        ]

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

        if _describe is not None:
            reason = _describe(winner[0], len(candidates) == 1)
        elif conflict_policy in {"a_wins", "b_wins"}:
            reason = f"Directory {winner[0]} wins"
        else:
            reason = "newest copy in group"
        for _, root in labelled_roots:
            current = indexes[root].files.get(key)
            if current is None:
                plan.operations.append(
                    _copy_operation(winner[2], root / relative, relative, reason, root)
                )
            elif not _same_content(winner[2], current[1]):
                plan.operations.append(
                    _copy_operation(winner[2], current[1].path, relative, reason, root)
                )
    return plan


# --------------------------------------------------------------------------- execution


def describe_failures(failures: Iterable[SyncFailure], *, limit: int = 3) -> str:
    """Summarize failed items in one or two sentences."""

    items = list(failures)
    if not items:
        return ""
    lines = [f"{item.relative_path}: {item.message}" for item in items[:limit]]
    if len(items) > limit:
        lines.append(f"{len(items) - limit} more item(s) failed.")
    return " ".join(lines)


def execute_plan(
    plan: SyncPlan,
    *,
    progress: Callable[[int, int, SyncOperation], None] | None = None,
    operation_started: Callable[[int, int, SyncOperation], None] | None = None,
) -> list[str]:
    """Execute a plan and return non-fatal warnings.

    Every operation is attempted. If any of them failed, one error describing all
    failures is raised after the rest of the plan has been completed.
    """

    from .executor import PlanExecutor

    report = PlanExecutor(plan, progress=progress, operation_started=operation_started).run()
    if report.failures:
        raise SyncError(describe_failures(report.failures))
    return report.warnings
