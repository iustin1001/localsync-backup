"""Runs must survive locked, changing, missing, and unwritable files."""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import threading
import time

import pytest

from app import executor as executor_module, file_ops
from app.errors import CancelToken, SourceLost, SyncCancelled, SyncError
from app.executor import ExecutionOptions, PlanExecutor
from app.shadow_copy import ShadowCopy, ShadowCopyError, SnapshotSession
from app.sync_engine import execute_plan, plan_multi_way, plan_one_to_many, plan_one_way
from conftest import held_open, windows_only


def run(plan, **options):
    executor = PlanExecutor(plan, ExecutionOptions(**{"lock_wait_seconds": 0.2, **options}))
    return executor.run()


def leftovers(folder: Path) -> list[str]:
    return [path.name for path in folder.rglob("*") if ".localsync-" in path.name]


class FakeSnapshots:
    """Stands in for Windows shadow copies by freezing a copy of the whole folder."""

    def __init__(self, volume: Path, frozen: Path, problem: str | None = None):
        self.volume = str(volume)
        self.frozen = frozen
        self.problem = problem
        self.created = 0
        self.deleted: list[str] = []

    def unavailable_reason(self, _path: str) -> str | None:
        return self.problem

    def volume_for(self, _path: str) -> str:
        return self.volume

    def create(self, volume: str) -> ShadowCopy:
        self.created += 1
        return ShadowCopy(f"shadow-{self.created}", volume, str(self.frozen), time.time())

    def delete(self, shadow_id: str) -> None:
        self.deleted.append(shadow_id)


# --------------------------------------------------------------------------- locks


@windows_only
def test_open_backup_file_is_replaced_like_during_a_drive_optimization(folders) -> None:
    source, destination = folders
    (source / "disk.avhdx").write_bytes(b"tonight")
    (destination / "disk.avhdx").write_bytes(b"yesterday")
    with held_open(destination / "disk.avhdx", share="all", attributes_only=True):
        report = run(plan_one_way(source, destination))
    assert report.failures == []
    assert (destination / "disk.avhdx").read_bytes() == b"tonight"


@windows_only
def test_one_locked_file_does_not_stop_the_others(folders) -> None:
    source, destination = folders
    for name in ("a.txt", "b.txt", "c.txt"):
        (source / name).write_text(f"new {name}", encoding="utf-8")
        (destination / name).write_text("old", encoding="utf-8")
    with held_open(destination / "b.txt", share="read") as holder:
        report = run(plan_one_way(source, destination))

    assert [op.relative_path for op in report.completed] == ["a.txt", "c.txt"]
    assert (destination / "c.txt").read_text(encoding="utf-8") == "new c.txt"
    assert (destination / "b.txt").read_text(encoding="utf-8") == "old"
    [failure] = report.failures
    assert failure.category == "locked"
    assert failure.relative_path == "b.txt"
    assert any(f"PID {holder.pid}" in owner for owner in failure.locked_by)
    assert "previous copy was kept" in failure.message
    assert leftovers(destination) == []


@windows_only
def test_a_finished_copy_waits_for_the_lock_instead_of_being_thrown_away(folders, monkeypatch) -> None:
    source, destination = folders
    for name in ("first.bin", "second.bin"):
        (source / name).write_bytes(b"new")
        (destination / name).write_bytes(b"old!")
    copies = []
    original = file_ops.copy_file

    def counting_copy(read_path, target, **options):
        copies.append(Path(read_path).name)
        return original(read_path, target, **options)

    monkeypatch.setattr(executor_module.file_ops, "copy_file", counting_copy)
    monkeypatch.setattr(executor_module, "QUICK_RETRY_DELAYS", (0.01,))
    messages: list[str] = []
    with held_open(destination / "first.bin", share="read") as holder:
        threading.Timer(1.0, holder.release).start()
        report = PlanExecutor(
            plan_one_way(source, destination),
            ExecutionOptions(lock_wait_seconds=20),
            status=messages.append,
        ).run()

    assert report.failures == []
    assert copies == ["first.bin", "second.bin"]
    assert (destination / "first.bin").read_bytes() == b"new"
    assert [op.relative_path for op in report.completed] == ["second.bin", "first.bin"]
    assert any("Waiting for 1 file in use" in message for message in messages)


@windows_only
def test_locked_source_is_reported_with_the_program_and_the_snapshot_reason(folders) -> None:
    source, destination = folders
    (source / "machine.vmrs").write_bytes(b"state" * 1000)
    provider = FakeSnapshots(source, source, problem="LocalSync is not running as administrator.")
    with SnapshotSession(provider) as session, held_open(
        source / "machine.vmrs", share="read_write", locked=True
    ) as holder:
        report = run(plan_one_way(source, destination), snapshots=session)
    [failure] = report.failures
    assert failure.category == "locked"
    assert failure.path == str(source / "machine.vmrs")
    assert f"PID {holder.pid}" in failure.message
    assert "not running as administrator" in failure.message
    assert provider.created == 0
    assert leftovers(destination) == []


@windows_only
def test_locked_source_is_read_from_a_snapshot(folders, tmp_path: Path) -> None:
    """The .VMRS failure: Hyper-V locks the state file of a running machine."""

    source, destination = folders
    (source / "machine.vmrs").write_bytes(b"state" * 1000)
    (source / "notes.txt").write_text("notes", encoding="utf-8")
    frozen = tmp_path / "frozen"
    shutil.copytree(source, frozen)
    provider = FakeSnapshots(source, frozen)
    with SnapshotSession(provider) as session:
        with held_open(source / "machine.vmrs", share="read_write", locked=True):
            report = run(plan_one_way(source, destination), snapshots=session)
        assert session.reasons == ["a source file was in use"]
    assert report.failures == []
    assert report.warnings == []
    assert (destination / "machine.vmrs").read_bytes() == b"state" * 1000
    assert (destination / "notes.txt").read_text(encoding="utf-8") == "notes"
    assert provider.created == 1
    assert provider.deleted == ["shadow-1"]


# --------------------------------------------------------------------------- mirrors


@windows_only
def test_nothing_is_deleted_after_a_failed_copy(folders) -> None:
    """A merged checkpoint: deleting the old child without the new parent loses the backup."""

    source, destination = folders
    (source / "disk.vhdx").write_bytes(b"merged parent")
    (destination / "disk.vhdx").write_bytes(b"old parent")
    (destination / "disk_checkpoint.avhdx").write_bytes(b"old child")
    plan = plan_one_way(source, destination, delete_extras=True)
    with held_open(destination / "disk.vhdx", share="read"):
        report = run(plan)
    assert report.failure_count == 1
    assert report.deletions_postponed == 1
    assert (destination / "disk.vhdx").read_bytes() == b"old parent"
    assert (destination / "disk_checkpoint.avhdx").exists()

    report = run(plan_one_way(source, destination, delete_extras=True))
    assert report.failures == []
    assert (destination / "disk.vhdx").read_bytes() == b"merged parent"
    assert not (destination / "disk_checkpoint.avhdx").exists()


@windows_only
def test_destinations_are_independent(tmp_path: Path) -> None:
    source = tmp_path / "source"
    good = tmp_path / "good"
    blocked = tmp_path / "blocked"
    for folder in (source, good, blocked):
        folder.mkdir()
    (source / "a.txt").write_text("new", encoding="utf-8")
    for folder in (good, blocked):
        (folder / "a.txt").write_text("old!", encoding="utf-8")
        (folder / "extra.txt").write_text("extra", encoding="utf-8")
    with held_open(blocked / "a.txt", share="read"):
        report = run(plan_one_to_many(source, [blocked, good], delete_extras=True))
    assert not (good / "extra.txt").exists()
    assert (good / "a.txt").read_text(encoding="utf-8") == "new"
    assert (blocked / "extra.txt").exists()
    assert report.deletions_postponed == 1


@windows_only
def test_a_file_renamed_only_by_case_survives_a_mirror(folders) -> None:
    source, destination = folders
    (source / "Report.txt").write_text("new content", encoding="utf-8")
    (destination / "report.txt").write_text("old", encoding="utf-8")
    report = run(plan_one_way(source, destination, delete_extras=True))
    assert report.failures == []
    assert [path.read_text(encoding="utf-8") for path in destination.iterdir()] == ["new content"]


def test_read_only_backup_files_can_be_updated_and_mirrored(folders) -> None:
    source, destination = folders
    (source / "keep.txt").write_text("new", encoding="utf-8")
    for name in ("keep.txt", "extra.txt"):
        (destination / name).write_text("old!", encoding="utf-8")
        os.chmod(destination / name, 0o444)
    report = run(plan_one_way(source, destination, delete_extras=True))
    assert report.failures == []
    assert (destination / "keep.txt").read_text(encoding="utf-8") == "new"
    assert not (destination / "extra.txt").exists()


def test_a_folder_that_only_holds_excluded_files_is_not_planned_for_deletion(folders) -> None:
    source, destination = folders
    (destination / "cache" / "deep").mkdir(parents=True)
    (destination / "cache" / "deep" / "keep.tmp").write_text("excluded", encoding="utf-8")
    (destination / "empty").mkdir()
    plan = plan_one_way(source, destination, delete_extras=True, exclusions=["*.tmp"])
    assert [op.relative_path for op in plan.operations] == ["empty"]


# --------------------------------------------------------------------------- unreadable places


def test_an_unreadable_source_folder_never_deletes_its_backup(folders, monkeypatch) -> None:
    source, destination = folders
    for root in folders:
        (root / "private").mkdir()
        (root / "private" / "secret.txt").write_text("secret", encoding="utf-8")
    (source / "public.txt").write_text("public", encoding="utf-8")
    (destination / "extra.txt").write_text("extra", encoding="utf-8")
    original = os.scandir

    def denied(path="."):
        if os.fspath(path) == str(source / "private"):
            raise PermissionError(13, "Access is denied", os.fspath(path))
        return original(path)

    monkeypatch.setattr("app.sync_engine.os.scandir", denied)
    plan = plan_one_way(source, destination, delete_extras=True)
    assert [problem.relative_path for problem in plan.problems] == ["private"]
    assert plan.problems[0].category == "access_denied"
    assert {(op.action, op.relative_path) for op in plan.operations} == {
        ("copy", "public.txt"),
        ("delete_file", "extra.txt"),
    }


def test_an_unreadable_folder_is_left_alone_in_two_way_mode(tmp_path: Path, monkeypatch) -> None:
    side_a = tmp_path / "a"
    side_b = tmp_path / "b"
    for root in (side_a, side_b):
        (root / "private").mkdir(parents=True)
    (side_a / "private" / "file.txt").write_text("newer but unreadable", encoding="utf-8")
    (side_b / "private" / "file.txt").write_text("older", encoding="utf-8")
    original = os.scandir

    def denied(path="."):
        if os.fspath(path) == str(side_a / "private"):
            raise PermissionError(13, "Access is denied", os.fspath(path))
        return original(path)

    monkeypatch.setattr("app.sync_engine.os.scandir", denied)
    plan = plan_multi_way([side_a], [side_b])
    assert plan.operations == []
    assert len(plan.problems) == 1


def test_one_missing_destination_does_not_stop_the_others(tmp_path: Path) -> None:
    source = tmp_path / "source"
    present = tmp_path / "present"
    source.mkdir()
    present.mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    plan = plan_one_to_many(source, [tmp_path / "unplugged", present])
    assert [problem.category for problem in plan.problems] == ["unavailable"]
    assert run(plan).failures == []
    assert (present / "a.txt").exists()
    with pytest.raises(SyncError, match="does not exist"):
        plan_one_to_many(source, [tmp_path / "unplugged"])


def test_a_file_replaced_by_a_folder_is_a_conflict_not_a_failed_run(folders) -> None:
    source, destination = folders
    (source / "data").mkdir()
    (source / "data" / "inner.txt").write_text("inner", encoding="utf-8")
    (source / "other.txt").write_text("other", encoding="utf-8")
    (destination / "data").write_text("a file", encoding="utf-8")
    plan = plan_one_way(source, destination, delete_extras=True)
    assert [conflict.relative_path for conflict in plan.conflicts] == ["data"]
    assert [op.relative_path for op in plan.operations] == ["other.txt"]


def test_losing_the_source_drive_ends_the_run_before_any_deletion(folders) -> None:
    source, destination = folders
    (source / "a.txt").write_text("a", encoding="utf-8")
    (destination / "extra.txt").write_text("extra", encoding="utf-8")
    plan = plan_one_way(source, destination, delete_extras=True)
    shutil.rmtree(source)
    with pytest.raises(SourceLost):
        run(plan)
    assert (destination / "extra.txt").exists()


def test_losing_a_destination_reports_the_rest_once(folders) -> None:
    source, destination = folders
    for index in range(5):
        (source / f"{index}.txt").write_text(str(index), encoding="utf-8")
    plan = plan_one_way(source, destination)
    shutil.rmtree(destination)
    destination.write_text("not a folder any more", encoding="utf-8")
    report = run(plan)
    assert report.failure_count == 2
    assert report.not_attempted == 4
    assert "4 further change(s) were not attempted" in report.failures[-1].message


# --------------------------------------------------------------------------- space, change, verify


def test_a_file_that_cannot_fit_is_not_even_started(folders, monkeypatch) -> None:
    source, destination = folders
    (source / "big.bin").write_bytes(b"x" * 4096)
    monkeypatch.setattr(executor_module.file_ops, "free_bytes", lambda _path: 1024)
    monkeypatch.setattr(
        executor_module.file_ops,
        "copy_file",
        lambda *_args, **_options: pytest.fail("The copy must not start"),
    )
    [failure] = run(plan_one_way(source, destination)).failures
    assert failure.category == "disk_full"
    assert "needs 4.0 KB" in failure.message


def test_a_changing_file_switches_to_a_snapshot(folders, tmp_path: Path, monkeypatch) -> None:
    source, destination = folders
    disk = source / "disk.vhdx"
    disk.write_bytes(b"consistent")
    frozen = tmp_path / "frozen"
    shutil.copytree(source, frozen)
    original = file_ops.copy_file

    def busy_copy(read_path, target, **options):
        written = original(read_path, target, **options)
        if Path(read_path) == disk:
            disk.write_bytes(b"torn" + os.urandom(4))
            os.utime(disk, ns=(time.time_ns(), time.time_ns() + 10**9))
        return written

    monkeypatch.setattr(executor_module.file_ops, "copy_file", busy_copy)
    provider = FakeSnapshots(source, frozen)
    with SnapshotSession(provider) as session:
        report = run(plan_one_way(source, destination), snapshots=session)
    assert report.failures == [] and report.warnings == []
    assert (destination / "disk.vhdx").read_bytes() == b"consistent"
    assert provider.created == 1


def test_a_changing_virtual_disk_without_snapshots_is_flagged(folders, monkeypatch) -> None:
    source, destination = folders
    disk = source / "disk.vhdx"
    disk.write_bytes(b"0" * 100)
    original = file_ops.copy_file
    clock = [time.time_ns()]

    def busy_copy(read_path, target, **options):
        written = original(read_path, target, **options)
        clock[0] += 10**9
        os.utime(disk, ns=(clock[0], clock[0]))
        return written

    monkeypatch.setattr(executor_module.file_ops, "copy_file", busy_copy)
    report = run(plan_one_way(source, destination))
    assert report.failures == []
    [warning] = report.warnings
    assert "may be inconsistent" in warning
    assert (destination / "disk.vhdx").exists()


def test_verification_catches_a_bad_copy_and_keeps_the_old_one(folders, monkeypatch) -> None:
    source, destination = folders
    (source / "a.bin").write_bytes(b"good" * 100)
    (destination / "a.bin").write_bytes(b"previous")
    original = file_ops.copy_file

    def bad_copy(read_path, target, **options):
        written = original(read_path, target, **options)
        with open(target, "r+b") as handle:
            handle.seek(10)
            handle.write(b"!")
        return written

    monkeypatch.setattr(executor_module.file_ops, "copy_file", bad_copy)
    [failure] = run(plan_one_way(source, destination), verify_copies=True).failures
    assert failure.category == "verification"
    assert (destination / "a.bin").read_bytes() == b"previous"
    assert leftovers(destination) == []

    monkeypatch.setattr(executor_module.file_ops, "copy_file", original)
    report = run(plan_one_way(source, destination), verify_copies=True)
    assert report.verified == 1 and report.failures == []


# --------------------------------------------------------------------------- versions, cancelling


def test_replaced_and_deleted_files_are_kept_as_previous_versions(folders) -> None:
    source, destination = folders
    (source / "docs").mkdir()
    (destination / "docs").mkdir()
    (source / "docs" / "plan.txt").write_text("second", encoding="utf-8")
    (destination / "docs" / "plan.txt").write_text("first", encoding="utf-8")
    (destination / "gone.txt").write_text("deleted", encoding="utf-8")
    options = {"versions_to_keep": 3, "run_label": "2026-01-02_03-04-05"}
    report = run(plan_one_way(source, destination, delete_extras=True), **options)
    saved = destination / file_ops.VERSIONS_DIRECTORY / "2026-01-02_03-04-05"
    assert report.failures == [] and report.versions_saved == 2
    assert (saved / "docs" / "plan.txt").read_text(encoding="utf-8") == "first"
    assert (saved / "gone.txt").read_text(encoding="utf-8") == "deleted"
    assert (destination / "docs" / "plan.txt").read_text(encoding="utf-8") == "second"
    # Neither mirroring nor two-way synchronization ever touches the saved versions.
    assert plan_one_way(source, destination, delete_extras=True).operations == []
    assert plan_multi_way([source], [destination]).operations == []


@windows_only
def test_versions_are_not_lost_when_the_file_is_locked(folders) -> None:
    source, destination = folders
    (source / "a.txt").write_text("second", encoding="utf-8")
    (destination / "a.txt").write_text("first", encoding="utf-8")
    with held_open(destination / "a.txt", share="read"):
        report = run(plan_one_way(source, destination), versions_to_keep=1, run_label="run")
    assert report.failure_count == 1 and report.versions_saved == 0
    assert (destination / "a.txt").read_text(encoding="utf-8") == "first"


def test_cancelling_leaves_the_old_backup_and_no_partial_file(folders) -> None:
    source, destination = folders
    (source / "a.bin").write_bytes(b"n" * (16 * 1024 * 1024))
    (source / "b.bin").write_bytes(b"n")
    (destination / "a.bin").write_bytes(b"old")
    token = CancelToken()
    executor = PlanExecutor(
        plan_one_way(source, destination),
        ExecutionOptions(cancel=token),
        bytes_progress=lambda _done, _total: token.cancel(),
    )
    with pytest.raises(SyncCancelled):
        executor.run()
    assert (destination / "a.bin").read_bytes() == b"old"
    assert not (destination / "b.bin").exists()
    assert leftovers(destination) == []


def test_unfinished_copies_are_never_synchronized(folders) -> None:
    source, destination = folders
    stray = f".disk.vhdx.localsync-{'0' * 32}.tmp"
    (source / stray).write_bytes(b"half a disk")
    (destination / stray).write_bytes(b"half a disk")
    plan = plan_one_way(source, destination, delete_extras=True)
    assert plan.operations == []
    assert plan.leftovers == [str(destination / stray)]
    assert plan_multi_way([source], [destination]).operations == []


def test_compatibility_wrapper_finishes_the_plan_before_raising(folders, monkeypatch) -> None:
    source, destination = folders
    for name in ("a.txt", "b.txt"):
        (source / name).write_text(name, encoding="utf-8")
    original = file_ops.copy_file

    def failing_copy(read_path, target, **options):
        if Path(read_path).name == "a.txt":
            raise OSError(5, "Input/output error")
        return original(read_path, target, **options)

    monkeypatch.setattr(executor_module.file_ops, "copy_file", failing_copy)
    with pytest.raises(SyncError, match="a.txt"):
        execute_plan(plan_one_way(source, destination))
    assert (destination / "b.txt").exists()


# --------------------------------------------------------------------------- snapshot sessions


def test_snapshot_paths_and_cleanup(tmp_path: Path) -> None:
    live = tmp_path / "live"
    frozen = tmp_path / "frozen"
    live.mkdir()
    frozen.mkdir()
    provider = FakeSnapshots(live, frozen)
    recorded: list[tuple[str, str]] = []

    class Recorder:
        def record_shadow_copy(self, shadow: ShadowCopy) -> None:
            recorded.append(("open", shadow.id))

        def forget_shadow_copy(self, shadow_id: str) -> None:
            recorded.append(("closed", shadow_id))

    session = SnapshotSession(provider, recorder=Recorder())
    assert session.read_path(live / "a" / "b.txt") == str(live / "a" / "b.txt")
    with session:
        assert session.activate(live / "a", "test") is True
        assert session.activate(live / "a", "again") is False
        assert Path(session.read_path(live / "a" / "b.txt")) == frozen / "a" / "b.txt"
        assert session.read_path(tmp_path / "elsewhere") == str(tmp_path / "elsewhere")
    assert recorded == [("open", "shadow-1"), ("closed", "shadow-1")]


def test_a_failed_snapshot_is_attempted_once_and_explained(tmp_path: Path) -> None:
    class Failing(FakeSnapshots):
        def create(self, _volume: str) -> ShadowCopy:
            self.created += 1
            raise ShadowCopyError("there is not enough free space for a shadow copy.")

    provider = Failing(tmp_path, tmp_path)
    with SnapshotSession(provider) as session:
        assert session.activate(tmp_path / "a", "test") is False
        assert session.activate(tmp_path / "b", "test") is False
    assert provider.created == 1
    assert "not enough free space" in session.unavailable
    assert SnapshotSession(provider, mode="off").activate(tmp_path, "test") is False


def test_a_file_that_disappears_mid_run_postpones_deletions(folders) -> None:
    """A checkpoint that is merged during the run must not cost the old backup its child."""

    source, destination = folders
    (source / "new-child.avhdx").write_bytes(b"child")
    (destination / "old-child.avhdx").write_bytes(b"old child")
    plan = plan_one_way(source, destination, delete_extras=True)
    (source / "new-child.avhdx").unlink()
    report = run(plan)
    assert report.failures == [] and report.deletions_postponed == 1
    assert (destination / "old-child.avhdx").exists()


def test_a_snapshot_dropped_by_windows_ends_the_run_without_deletions(
    folders, tmp_path: Path
) -> None:
    source, destination = folders
    (source / "disk.vhdx").write_bytes(b"disk")
    (destination / "old.vhdx").write_bytes(b"old")
    frozen = tmp_path / "frozen"
    shutil.copytree(source, frozen)
    with SnapshotSession(FakeSnapshots(source, frozen), mode="always") as session:
        session.activate(source, "test")
        plan = plan_one_way(source, destination, delete_extras=True, reader=session.read_path)
        shutil.rmtree(frozen)
        with pytest.raises(SourceLost, match="Windows removed the snapshot"):
            run(plan, snapshots=session)
    assert (destination / "old.vhdx").exists()


def test_quick_retries_have_a_limit_for_the_whole_run(folders, monkeypatch) -> None:
    source, destination = folders
    for index in range(40):
        (source / f"{index}.txt").write_text("new", encoding="utf-8")
        (destination / f"{index}.txt").write_text("old!", encoding="utf-8")

    def always_locked(_source, target) -> None:
        raise file_ops.FileInUseError(13, "in use", str(target))

    waits: list[float] = []
    monkeypatch.setattr(executor_module.file_ops, "replace_file", always_locked)
    monkeypatch.setattr(CancelToken, "wait", lambda _self, seconds: waits.append(seconds))
    monkeypatch.setattr(executor_module, "QUICK_RETRY_BUDGET_SECONDS", 3.0)
    lookups: list[object] = []
    monkeypatch.setattr(
        executor_module.file_ops, "lock_owners", lambda path: lookups.append(path) or ["x.exe"]
    )
    monkeypatch.setattr(executor_module, "MAX_OWNER_LOOKUPS", 5)
    report = run(plan_one_way(source, destination), lock_wait_seconds=0)
    assert report.failure_count == 40
    assert sum(waits) < 5
    assert len(lookups) == 5


def test_system_folders_of_a_whole_drive_are_ignored(folders, monkeypatch) -> None:
    source, destination = folders
    for root in folders:
        for name in ("$RECYCLE.BIN", "System Volume Information"):
            (root / name).mkdir()
            (root / name / "inside.txt").write_text("system", encoding="utf-8")
    (destination / "folder" / "$RECYCLE.BIN").mkdir(parents=True)
    monkeypatch.setattr("app.sync_engine.os.path.ismount", lambda _path: True)
    plan = plan_one_way(source, destination, delete_extras=True)
    assert [op.relative_path for op in plan.operations] == ["folder/$RECYCLE.BIN", "folder"]
    monkeypatch.setattr("app.sync_engine.os.path.ismount", lambda _path: False)
    assert len(plan_one_way(source, destination, delete_extras=True).operations) == 2
    shutil.rmtree(source / "$RECYCLE.BIN")
    assert len(plan_one_way(source, destination, delete_extras=True).operations) == 4
