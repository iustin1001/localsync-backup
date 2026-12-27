"""Make sure only one LocalSync process uses a database at a time.

Two schedulers would run every backup twice and treat each other's unfinished
copies as leftovers of a crash.
"""

from __future__ import annotations

import os
from pathlib import Path
import time

if os.name == "nt":
    import msvcrt
else:
    import fcntl


# Locking one byte far behind the end leaves the process ID in the file readable.
_LOCK_OFFSET = 1 << 30


class AlreadyRunning(RuntimeError):
    """Another process already uses the same database."""


class InstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self._descriptor: int | None = None

    def acquire(self, *, wait_seconds: float = 10) -> None:
        """Take the lock. A restart waits briefly for the previous process to end."""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + wait_seconds
        while True:
            try:
                self._try_lock(descriptor)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    os.close(descriptor)
                    raise AlreadyRunning(
                        f"Another LocalSync process is already using {self.path.with_suffix('.db')}."
                    ) from exc
                time.sleep(0.25)
        os.lseek(descriptor, 0, os.SEEK_SET)
        os.ftruncate(descriptor, 0)
        os.write(descriptor, f"{os.getpid()}\n".encode("ascii"))
        self._descriptor = descriptor

    @staticmethod
    def _try_lock(descriptor: int) -> None:
        if os.name == "nt":
            os.lseek(descriptor, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self) -> None:
        if self._descriptor is None:
            return
        descriptor, self._descriptor = self._descriptor, None
        try:
            if os.name == "nt":
                os.lseek(descriptor, _LOCK_OFFSET, os.SEEK_SET)
                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(descriptor)
