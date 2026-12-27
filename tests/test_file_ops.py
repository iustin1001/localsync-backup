"""File primitives, tested against real locks held by a separate process."""

from __future__ import annotations

import os
from pathlib import Path
import stat
import time

import pytest

from app import file_ops
from app.errors import CancelToken, SyncCancelled
from conftest import held_open, windows_only


def make_pair(tmp_path: Path) -> tuple[Path, Path]:
    new = tmp_path / "new.bin"
    old = tmp_path / "old.bin"
    new.write_bytes(b"new" * 1000)
    old.write_bytes(b"old" * 1000)
    return new, old


@windows_only
def test_plain_replace_reports_access_denied_for_an_open_file(tmp_path: Path) -> None:
    """Documents the Windows behaviour that caused the original failure."""

    new, old = make_pair(tmp_path)
    with held_open(old, share="all", attributes_only=True):
        with pytest.raises(PermissionError) as caught:
            os.replace(new, old)
    assert caught.value.winerror == file_ops.ERROR_ACCESS_DENIED


@windows_only
@pytest.mark.parametrize("attributes_only", [True, False])
def test_replace_succeeds_while_a_cooperative_program_has_the_file_open(
    tmp_path: Path, attributes_only: bool
) -> None:
    """The drive optimizer and most scanners open files in this cooperative way."""

    new, old = make_pair(tmp_path)
    with held_open(old, share="all", attributes_only=attributes_only):
        file_ops.replace_file(new, old)
    assert old.read_bytes().startswith(b"new")
    assert not new.exists()


@windows_only
def test_replace_names_an_exclusive_lock_and_keeps_both_files(tmp_path: Path) -> None:
    new, old = make_pair(tmp_path)
    with held_open(old, share="read_write") as holder:
        with pytest.raises(file_ops.FileInUseError):
            file_ops.replace_file(new, old)
        owners = file_ops.lock_owners(old)
        assert any(f"PID {holder.pid}" in owner for owner in owners), owners
        assert old.read_bytes().startswith(b"old")
        assert new.read_bytes().startswith(b"new")
    file_ops.replace_file(new, old)
    assert old.read_bytes().startswith(b"new")
    assert file_ops.lock_owners(old) == []


def test_replace_and_delete_handle_read_only_files(tmp_path: Path) -> None:
    new, old = make_pair(tmp_path)
    os.chmod(old, stat.S_IREAD)
    file_ops.replace_file(new, old)
    assert old.read_bytes().startswith(b"new")

    os.chmod(old, stat.S_IREAD)
    file_ops.remove_file(old)
    assert not old.exists()


def test_copy_keeps_time_and_attributes_and_reports_progress(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    target = tmp_path / "target.bin"
    source.write_bytes(os.urandom(9 * 1024 * 1024))
    os.utime(source, ns=(1_700_000_000_123_456_700, 1_700_000_000_123_456_700))
    os.chmod(source, stat.S_IREAD)
    seen: list[int] = []
    try:
        assert file_ops.copy_file(source, target, progress=seen.append) == source.stat().st_size
        assert file_ops.files_match(source, target)
        assert target.stat().st_mtime_ns == source.stat().st_mtime_ns
        assert not target.stat().st_mode & stat.S_IWRITE
        assert seen[-1] == source.stat().st_size
        assert seen == sorted(seen)
    finally:
        os.chmod(source, stat.S_IREAD | stat.S_IWRITE)
        if target.exists():
            os.chmod(target, stat.S_IREAD | stat.S_IWRITE)


def test_copy_stops_when_cancelled(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * (24 * 1024 * 1024))
    token = CancelToken()
    with pytest.raises(SyncCancelled):
        file_ops.copy_file(
            source, tmp_path / "target.bin", progress=lambda _done: token.cancel(), cancel=token
        )


def test_errors_inside_the_progress_callback_are_not_swallowed(tmp_path: Path) -> None:
    source = tmp_path / "source.bin"
    source.write_bytes(b"x" * (12 * 1024 * 1024))

    def explode(_done: int) -> None:
        raise ZeroDivisionError

    with pytest.raises(ZeroDivisionError):
        file_ops.copy_file(source, tmp_path / "target.bin", progress=explode)


def test_files_match_notices_a_single_different_byte(tmp_path: Path) -> None:
    left = tmp_path / "left.bin"
    right = tmp_path / "right.bin"
    content = bytearray(os.urandom(5 * 1024 * 1024))
    left.write_bytes(content)
    content[-2] ^= 0xFF
    right.write_bytes(content)
    assert not file_ops.files_match(left, right)


def test_reading_does_not_block_other_programs(tmp_path: Path) -> None:
    path = tmp_path / "document.txt"
    path.write_bytes(b"content")
    with file_ops.open_shared(path) as handle:
        path.rename(tmp_path / "renamed.txt")
        assert handle.read(7) == b"content"


def test_error_categories() -> None:
    assert file_ops.classify_os_error(FileNotFoundError(2, "missing")) == "missing"
    assert file_ops.classify_os_error(OSError(28, "No space left on device")) == "disk_full"
    if os.name == "nt":
        cases = {
            5: "access_denied",
            32: "locked",
            33: "locked",
            112: "disk_full",
            53: "unavailable",
            21: "unavailable",
            1117: "device_error",
            206: "invalid_name",
        }
        for code, category in cases.items():
            assert file_ops.classify_os_error(OSError(None, "x", "f", code)) == category, code


def test_temporary_names_are_recognised_and_only_abandoned_ones_are_removed(tmp_path: Path) -> None:
    file_ops.set_instance_identity("this installation")
    active = file_ops.new_temporary(tmp_path / ("long" * 60 + ".vhdx"))
    abandoned = file_ops.new_temporary(tmp_path / "disk.vhdx")
    foreign = tmp_path / f".other.vhdx.localsync-{'ab' * 16}.tmp"
    normal = tmp_path / ".notes.tmp"
    for path in (active, abandoned, foreign, normal):
        path.write_bytes(b"12345")
    assert len(active.name) < 255
    assert all(file_ops.is_internal_name(path.name) for path in (active, abandoned, foreign))
    assert not file_ops.is_internal_name(normal.name)

    # A crash forgets which files were being written, so only the marker remains.
    file_ops.release_temporary(abandoned)
    assert file_ops.remove_stale_temporaries([active, abandoned, foreign, normal]) == (1, 5)
    assert active.exists() and foreign.exists() and normal.exists()
    assert not abandoned.exists()
    # Another computer's unfinished copy is trusted for two days.
    assert file_ops.is_stale_temporary(foreign, now=time.time() + 3 * 86400)
    file_ops.discard_temporary(active)
    assert not active.exists()


@windows_only
def test_long_paths_get_the_extended_prefix() -> None:
    assert file_ops.extended_path("C:\\short") == "C:\\short"
    assert file_ops.extended_path("C:/" + "a" * 250).startswith("\\\\?\\C:\\a")
    assert file_ops.extended_path("\\\\server\\share\\" + "a" * 250).startswith("\\\\?\\UNC\\server")
