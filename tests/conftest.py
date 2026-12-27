"""Shared helpers for tests that need files held open by another program."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys

import pytest


READ_SHARING = {"none": 0, "read": 1, "read_write": 3, "all": 7}

_HOLDER = r"""
import ctypes, sys
from ctypes import wintypes
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateFileW.restype = wintypes.HANDLE
kernel32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                 wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
path, access, share, lock = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4] == "1"
handle = kernel32.CreateFileW(path, access, share, None, 3, 0, None)
if handle == wintypes.HANDLE(-1).value:
    print("error", ctypes.get_last_error(), flush=True); sys.exit(1)
if lock:
    kernel32.LockFile.argtypes = [wintypes.HANDLE] + [wintypes.DWORD] * 4
    if not kernel32.LockFile(handle, 0, 0, 0xFFFFFFFF, 0):
        print("error", ctypes.get_last_error(), flush=True); sys.exit(1)
print("ready", flush=True)
sys.stdin.readline()
"""


class Holder:
    def __init__(self, process: subprocess.Popen[str]):
        self.process = process

    @property
    def pid(self) -> int:
        return self.process.pid

    def release(self) -> None:
        if self.process.poll() is None:
            self.process.stdin.write("\n")
            self.process.stdin.flush()
            self.process.wait(timeout=10)


@contextmanager
def held_open(
    path: Path, *, share: str = "read_write", attributes_only: bool = False, locked: bool = False
):
    """Keep a file open in a separate process, exactly like another program would."""

    access = 0x0080 if attributes_only else 0x80000000
    if locked:
        access |= 0x40000000
    # The base interpreter avoids the extra launcher process of a virtual environment.
    interpreter = getattr(sys, "_base_executable", None) or sys.executable
    process = subprocess.Popen(
        [interpreter, "-I", "-c", _HOLDER, str(path), str(access), str(READ_SHARING[share]), "1" if locked else "0"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    holder = Holder(process)
    try:
        answer = process.stdout.readline().strip()
        assert answer == "ready", answer
        yield holder
    finally:
        holder.release()
        process.stdin.close()
        process.stdout.close()


windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows file locking")


@pytest.fixture
def folders(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    return source, destination
