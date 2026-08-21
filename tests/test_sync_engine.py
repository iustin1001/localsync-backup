import os
from pathlib import Path
import time

import pytest

from app.sync_engine import (
    SyncError,
    execute_plan,
    normalize_roots,
    plan_multi_way,
    plan_one_to_many,
    plan_one_way,
    plan_two_way,
    snapshot,
)


def write(path: Path, content: str, mtime_ns: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if mtime_ns is not None:
        os.utime(path, ns=(mtime_ns, mtime_ns))


def test_one_way_copies_new_and_changed_files(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    write(source / "new.txt", "new")
    write(source / "nested" / "changed.txt", "source version")
    write(destination / "nested" / "changed.txt", "old")

    plan = plan_one_way(source, destination)

    assert plan.summary["copies"] == 2
    execute_plan(plan)
    assert (destination / "new.txt").read_text(encoding="utf-8") == "new"
    assert (destination / "nested" / "changed.txt").read_text(encoding="utf-8") == "source version"


def test_one_way_mirror_deletes_destination_extras(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    write(destination / "extra" / "old.txt", "remove me")

    plan = plan_one_way(source, destination, delete_extras=True)

    assert plan.summary["files_deleted"] == 1
    assert plan.summary["directories_deleted"] == 1
    execute_plan(plan)
    assert not (destination / "extra").exists()


def test_two_way_newest_wins_and_unique_files_are_preserved(tmp_path: Path) -> None:
    side_a = tmp_path / "a"
    side_b = tmp_path / "b"
    side_a.mkdir()
    side_b.mkdir()
    write(side_a / "shared.txt", "new from A", 2_000_000_000)
    write(side_b / "shared.txt", "old from B", 1_000_000_000)
    write(side_b / "only-b.txt", "unique", 1_000_000_000)

    plan = plan_two_way(side_a, side_b, conflict_policy="newer")
    execute_plan(plan)

    assert (side_b / "shared.txt").read_text(encoding="utf-8") == "new from A"
    assert (side_a / "only-b.txt").read_text(encoding="utf-8") == "unique"


def test_two_way_reports_equal_timestamp_conflict(tmp_path: Path) -> None:
    side_a = tmp_path / "a"
    side_b = tmp_path / "b"
    side_a.mkdir()
    side_b.mkdir()
    write(side_a / "shared.txt", "version A", 1_000_000_000)
    write(side_b / "shared.txt", "version B", 1_000_000_000)

    plan = plan_two_way(side_a, side_b)

    assert plan.summary["conflicts"] == 1
    assert plan.summary["copies"] == 0


def test_exclusions_apply_at_any_depth(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    write(source / "keep.txt", "yes")
    write(source / "cache" / "ignore.tmp", "no")
    write(source / "nested" / ".git" / "config", "no")

    plan = plan_one_way(source, destination, exclusions=["*.tmp", ".git"])
    execute_plan(plan)

    assert (destination / "keep.txt").exists()
    assert not (destination / "cache" / "ignore.tmp").exists()
    assert not (destination / "nested" / ".git").exists()


def test_nested_directories_are_rejected(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)

    with pytest.raises(SyncError, match="inside one another"):
        normalize_roots(parent, child)


def test_one_source_can_sync_to_multiple_destinations(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destinations = [tmp_path / "backup-one", tmp_path / "backup-two"]
    source.mkdir()
    for destination in destinations:
        destination.mkdir()
    write(source / "shared" / "document.txt", "one source")

    plan = plan_one_to_many(source, destinations)
    execute_plan(plan)

    assert plan.summary["copies"] == 2
    for destination in destinations:
        assert (destination / "shared" / "document.txt").read_text(encoding="utf-8") == "one source"


def test_multi_way_converges_all_group_paths(tmp_path: Path) -> None:
    roots_a = [tmp_path / "a-one", tmp_path / "a-two"]
    roots_b = [tmp_path / "b-one", tmp_path / "b-two"]
    for root in roots_a + roots_b:
        root.mkdir()
    write(roots_a[0] / "shared.txt", "newest", 3_000_000_000)
    write(roots_b[0] / "shared.txt", "older", 2_000_000_000)
    write(roots_b[1] / "unique.txt", "everywhere", 1_000_000_000)

    plan = plan_multi_way(roots_a, roots_b, conflict_policy="newer")
    execute_plan(plan)

    for root in roots_a + roots_b:
        assert (root / "shared.txt").read_text(encoding="utf-8") == "newest"
        assert (root / "unique.txt").read_text(encoding="utf-8") == "everywhere"


def test_source_removed_after_planning_is_retried_without_failure(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    disappearing = source / "temporary.vhd"
    write(disappearing, "temporary")
    plan = plan_one_way(source, destination)
    disappearing.unlink()
    completed = []

    warnings = execute_plan(
        plan,
        progress=lambda _index, _total, operation: completed.append(operation),
    )

    assert completed == []
    assert len(warnings) == 1
    assert "will be retried" in warnings[0]
    assert not (destination / "temporary.vhd").exists()


def test_snapshot_stops_after_preview_deadline(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()

    with pytest.raises(SyncError, match="time limit"):
        snapshot(root, deadline=time.monotonic() - 1)
