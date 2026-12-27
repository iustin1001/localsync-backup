"""Read files from a Volume Shadow Copy instead of from the live disk.

A shadow copy is a frozen, point-in-time view of a whole volume that Windows can
create in a second. Files that are locked by a running program can be read from
it, and every file in it belongs to the same moment. That matters for running
virtual machines and databases: copying their files one after another from the
live disk mixes old and new data, and such a copy may not start again.
"""

from __future__ import annotations

from dataclasses import dataclass
import ctypes
import json
import logging
import ntpath
import os
from pathlib import PurePath
import re
import subprocess
import threading
import time
from typing import Callable, Protocol

from .windows_shell import is_elevated, run_powershell


logger = logging.getLogger("localsync.snapshots")

SNAPSHOT_MODES = ("auto", "always", "off")

# Files that belong to a running program and are only useful as a consistent set.
LIVE_FILE_SUFFIXES = {
    ".vhd", ".vhdx", ".avhd", ".avhdx", ".vhds", ".vmrs", ".vmcx", ".vmgs", ".vsv",
    ".vmdk", ".vmem", ".vmsn", ".vdi", ".hdd", ".qcow2",
    ".mdf", ".ndf", ".ldf", ".edb", ".pst",
}

_CREATE_ERRORS = {
    1: "Windows denied access. LocalSync must run as administrator.",
    2: "Windows rejected the request.",
    3: "the drive was not found.",
    4: "this drive does not support shadow copies.",
    5: "this Windows edition does not support this kind of shadow copy.",
    6: "there is not enough free space for a shadow copy.",
    7: "the drive is busy.",
    8: "the maximum number of shadow copies has been reached.",
    9: "another shadow copy is being created right now.",
    10: "a storage provider refused the shadow copy.",
    11: "the shadow copy provider is not registered.",
    12: "the shadow copy provider failed.",
}

_CREATE_SCRIPT = """
$ErrorActionPreference = 'Stop'
$created = Invoke-CimMethod -ClassName Win32_ShadowCopy -MethodName Create -Arguments @{
    Volume = $env:LOCALSYNC_SHADOW_VOLUME
    Context = 'ClientAccessible'
}
if ($created.ReturnValue -ne 0) {
    @{ code = [int]$created.ReturnValue } | ConvertTo-Json -Compress
    exit 0
}
$shadow = Get-CimInstance Win32_ShadowCopy | Where-Object { $_.ID -eq $created.ShadowID }
@{ code = 0; id = [string]$created.ShadowID; device = [string]$shadow.DeviceObject } |
    ConvertTo-Json -Compress
"""

_DELETE_SCRIPT = """
$ErrorActionPreference = 'Stop'
$shadow = Get-CimInstance Win32_ShadowCopy | Where-Object { $_.ID -eq $env:LOCALSYNC_SHADOW_ID }
if ($null -ne $shadow) { $shadow | Remove-CimInstance }
"""


# Windows creates one shadow copy at a time and rejects a second request meanwhile.
_BUSY_CODES = {7, 9}
_BUSY_PAUSES = (5, 15, 30)
_creation_guard = threading.Lock()


class ShadowCopyError(Exception):
    """A shadow copy could not be created or removed."""


def _powershell_error(text: str) -> str:
    """Keep the sentence that explains a PowerShell error and drop the code excerpt."""

    message = re.split(r"\sAt line:\d+", " ".join(text.split()), maxsplit=1)[0]
    return re.sub(r"^[\w-]+ : ", "", message).strip()[:300]


@dataclass(frozen=True)
class ShadowCopy:
    id: str
    volume: str
    device: str
    created_at: float


class ShadowProvider(Protocol):
    def unavailable_reason(self, path: str) -> str | None: ...

    def volume_for(self, path: str) -> str: ...

    def create(self, volume: str) -> ShadowCopy: ...

    def delete(self, shadow_id: str) -> None: ...


class WindowsShadowProvider:
    """Create short-lived shadow copies through the Windows management interface."""

    create_timeout_seconds = 180
    delete_timeout_seconds = 120

    def unavailable_reason(self, path: str) -> str | None:
        """Explain why no shadow copy can be used for a path, or return None."""

        if os.name != "nt":
            return "Snapshots are available only on Windows."
        if not is_elevated():
            return "LocalSync is not running as administrator, which Windows requires for snapshots."
        if path.startswith("\\\\") and not path.startswith("\\\\?\\"):
            return "Snapshots are not available for network folders."
        try:
            # 3 is a fixed disk. Removable, network, and optical drives are excluded.
            if ctypes.windll.kernel32.GetDriveTypeW(self.volume_for(path)) != 3:
                return "Snapshots are available only for internal drives."
        except OSError as exc:
            return f"The drive could not be checked: {exc}"
        return None

    def volume_for(self, path: str) -> str:
        buffer = ctypes.create_unicode_buffer(1024)
        if not ctypes.windll.kernel32.GetVolumePathNameW(
            ctypes.c_wchar_p(os.path.abspath(path)), buffer, len(buffer)
        ):
            raise ctypes.WinError()
        return buffer.value

    def create(self, volume: str) -> ShadowCopy:
        with _creation_guard:
            for pause in (*_BUSY_PAUSES, None):
                payload = self._request(volume)
                code = int(payload.get("code", -1))
                if code not in _BUSY_CODES or pause is None:
                    break
                logger.info("Windows is busy with another snapshot, trying again in %s s", pause)
                time.sleep(pause)
        if code != 0:
            raise ShadowCopyError(
                "The snapshot failed: " + _CREATE_ERRORS.get(code, f"Windows error {code}.")
            )
        shadow_id = str(payload.get("id") or "")
        device = str(payload.get("device") or "").rstrip("\\")
        if not shadow_id or not device:
            raise ShadowCopyError("Windows created a snapshot but did not say where it is.")
        return ShadowCopy(shadow_id, volume, device, time.time())

    def _request(self, volume: str) -> dict[str, object]:
        try:
            result = run_powershell(
                _CREATE_SCRIPT,
                timeout=self.create_timeout_seconds,
                variables={"LOCALSYNC_SHADOW_VOLUME": volume},
            )
        except subprocess.TimeoutExpired as exc:
            raise ShadowCopyError("Windows did not finish creating the snapshot in time.") from exc
        except OSError as exc:
            raise ShadowCopyError(f"PowerShell could not be started: {exc}") from exc
        try:
            payload = json.loads(result.stdout.strip())
        except json.JSONDecodeError as exc:
            raise ShadowCopyError(
                _powershell_error(result.stderr) or "Windows returned no answer."
            ) from exc
        if not isinstance(payload, dict):
            raise ShadowCopyError("Windows returned an unreadable answer.")
        return payload

    def delete(self, shadow_id: str) -> None:
        try:
            result = run_powershell(
                _DELETE_SCRIPT,
                timeout=self.delete_timeout_seconds,
                variables={"LOCALSYNC_SHADOW_ID": shadow_id},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ShadowCopyError(f"The snapshot could not be removed: {exc}") from exc
        if result.returncode != 0:
            raise ShadowCopyError(
                f"The snapshot could not be removed: {_powershell_error(result.stderr)}"
            )


class ShadowRecorder(Protocol):
    """Remembers open snapshots so a crash cannot leave them behind forever."""

    def record_shadow_copy(self, shadow: ShadowCopy) -> None: ...

    def forget_shadow_copy(self, shadow_id: str) -> None: ...


class SnapshotSession:
    """The snapshots used by one run. Leaving the ``with`` block removes all of them."""

    def __init__(
        self,
        provider: ShadowProvider,
        *,
        mode: str = "auto",
        recorder: ShadowRecorder | None = None,
        on_create: Callable[[str], None] | None = None,
        off_reason: str | None = None,
    ):
        self.provider = provider
        self.off_reason = off_reason or "Snapshots are turned off for this group."
        self.mode = mode
        self.recorder = recorder
        self.on_create = on_create
        self.reasons: list[str] = []
        self.unavailable: str | None = None
        self._active: dict[str, ShadowCopy] = {}
        self._failed: set[str] = set()

    def __enter__(self) -> "SnapshotSession":
        return self

    def __exit__(self, *_details: object) -> None:
        self.close()

    @property
    def active(self) -> bool:
        return bool(self._active)

    def _shadow_for(self, path: str) -> ShadowCopy | None:
        # The longest match wins, because a volume can be mounted inside another one.
        candidates = [
            shadow
            for volume, shadow in self._active.items()
            if os.path.normcase(path).startswith(os.path.normcase(volume))
        ]
        return max(candidates, key=lambda shadow: len(shadow.volume), default=None)

    def covers(self, path: str | PurePath) -> bool:
        return self._shadow_for(os.path.abspath(os.fspath(path))) is not None

    def read_path(self, path: str | PurePath) -> str:
        """Return where a file must be read from: the snapshot, or the live disk."""

        text = os.path.abspath(os.fspath(path))
        shadow = self._shadow_for(text)
        if shadow is None:
            return os.fspath(path)
        relative = text[len(shadow.volume) :].lstrip("\\/")
        join = ntpath.join if shadow.device.startswith("\\\\") else os.path.join
        # The trailing separator is required when the volume root itself is read.
        return join(shadow.device, relative) if relative else shadow.device + os.sep

    def activate(self, path: str | PurePath, reason: str) -> bool:
        """Start using a snapshot for a path. Return whether a new one was created."""

        if self.mode == "off":
            self.unavailable = self.off_reason
            return False
        text = os.path.abspath(os.fspath(path))
        if self._shadow_for(text) is not None:
            return False
        problem = self.provider.unavailable_reason(text)
        if problem:
            self.unavailable = problem
            return False
        try:
            volume = self.provider.volume_for(text)
        except OSError as exc:
            self.unavailable = f"The drive could not be identified: {exc}"
            return False
        if volume in self._failed:
            return False
        if self.on_create is not None:
            self.on_create(volume)
        started = time.monotonic()
        try:
            shadow = self.provider.create(volume)
        except ShadowCopyError as exc:
            self._failed.add(volume)
            self.unavailable = str(exc)
            logger.warning("No snapshot of %s could be created: %s", volume, exc)
            return False
        self._active[volume] = shadow
        self.reasons.append(reason)
        logger.info(
            "Created a snapshot of %s in %.1f s (%s)", volume, time.monotonic() - started, reason
        )
        if self.recorder is not None:
            try:
                self.recorder.record_shadow_copy(shadow)
            except Exception:
                logger.exception("Could not remember the snapshot %s", shadow.id)
        return True

    def close(self) -> None:
        for volume, shadow in list(self._active.items()):
            del self._active[volume]
            try:
                self.provider.delete(shadow.id)
            except ShadowCopyError as exc:
                # The recorder still knows about it, so the next start tries again.
                logger.warning("%s", exc)
                continue
            logger.info("Removed the snapshot of %s", volume)
            if self.recorder is not None:
                try:
                    self.recorder.forget_shadow_copy(shadow.id)
                except Exception:
                    logger.exception("Could not forget the snapshot %s", shadow.id)


def is_live_file(path: str) -> bool:
    """Return whether a file usually belongs to a running program."""

    return os.path.splitext(path)[1].casefold() in LIVE_FILE_SUFFIXES
