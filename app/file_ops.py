"""Filesystem primitives that keep working while files are in use.

Windows answers "Access is denied" (error 5) when a program replaces a file that
any other process has open, even when every permission is correct. The scheduled
drive optimizer, virus scanners, search indexing, and network clients all open
files for a moment, so a backup tool has to expect it. The helpers here use the
POSIX rename semantics Windows offers for exactly this case, tell a lock apart
from a real permission problem, and can name the program holding the file.
"""

from __future__ import annotations

from contextlib import contextmanager
import ctypes
import errno
import hashlib
import logging
import os
from pathlib import Path
import platform
import re
import shutil
import stat
import threading
import time
from typing import BinaryIO, Callable, Iterable, Iterator
from uuid import uuid4

from .errors import CancelToken, SyncCancelled


logger = logging.getLogger("localsync.files")

IS_WINDOWS = os.name == "nt"
COPY_CHUNK_BYTES = 4 * 1024 * 1024
# Large copies bypass the system cache: it is slightly faster and does not evict
# everything else from memory while a virtual disk is being backed up.
UNBUFFERED_COPY_BYTES = 256 * 1024 * 1024
# Flushing every small file would make large folder trees very slow. Flushing the
# big ones means a power cut cannot leave an empty file where a backup used to be.
FLUSH_FILE_BYTES = 8 * 1024 * 1024
FOREIGN_TEMPORARY_MAX_AGE_SECONDS = 48 * 3600

TEMPORARY_PATTERN = re.compile(r"^\..*\.localsync-([0-9a-f]{32})\.tmp$", re.DOTALL)
VERSIONS_DIRECTORY = ".localsync-versions"

_IO_REPARSE_TAG_MOUNT_POINT = 0xA0000003

# Windows error codes, named because the numbers alone say nothing.
ERROR_INVALID_FUNCTION = 1
ERROR_FILE_NOT_FOUND = 2
ERROR_PATH_NOT_FOUND = 3
ERROR_ACCESS_DENIED = 5
ERROR_NOT_READY = 21
ERROR_CRC = 23
ERROR_SHARING_VIOLATION = 32
ERROR_LOCK_VIOLATION = 33
ERROR_HANDLE_DISK_FULL = 39
ERROR_NOT_SUPPORTED = 50
ERROR_INVALID_PARAMETER = 87
ERROR_DISK_FULL = 112
ERROR_INVALID_NAME = 123
ERROR_BAD_PATHNAME = 161
ERROR_FILENAME_EXCED_RANGE = 206
ERROR_DELETE_PENDING = 303
ERROR_IO_DEVICE = 1117
ERROR_USER_MAPPED_FILE = 1224
ERROR_REQUEST_ABORTED = 1235
ERROR_DISK_QUOTA_EXCEEDED = 1295

_LOCK_WINERRORS = {
    ERROR_SHARING_VIOLATION,
    ERROR_LOCK_VIOLATION,
    ERROR_DELETE_PENDING,
    ERROR_USER_MAPPED_FILE,
}
_DISK_FULL_WINERRORS = {ERROR_DISK_FULL, ERROR_HANDLE_DISK_FULL, ERROR_DISK_QUOTA_EXCEEDED}
# Drives and network shares that went away: not ready, network path not found,
# unexpected network error, name deleted, bad network name, semaphore timeout,
# no such device, device not connected, network and host unreachable.
_UNAVAILABLE_WINERRORS = {ERROR_NOT_READY, 53, 55, 59, 64, 67, 121, 433, 1167, 1231, 1232}
_DEVICE_WINERRORS = {ERROR_CRC, 483, ERROR_IO_DEVICE}
_NAME_WINERRORS = {ERROR_INVALID_NAME, ERROR_BAD_PATHNAME, ERROR_FILENAME_EXCED_RANGE}

_LOCK_ERRNOS = {errno.EBUSY, getattr(errno, "ETXTBSY", errno.EBUSY)}
_DISK_FULL_ERRNOS = {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC), errno.EFBIG}
_UNAVAILABLE_ERRNOS = {
    getattr(errno, name)
    for name in (
        "ENODEV",
        "ENXIO",
        "ESTALE",
        "EROFS",
        "ENOTCONN",
        "ECONNRESET",
        "ECONNABORTED",
        "EHOSTDOWN",
        "EHOSTUNREACH",
        "ENETUNREACH",
        "ETIMEDOUT",
    )
    if hasattr(errno, name)
}


class FileInUseError(PermissionError):
    """Another program has a file open in a way that blocks the requested change."""


def classify_os_error(exc: BaseException) -> str:
    """Return a stable category for an operating-system error."""

    if isinstance(exc, FileInUseError):
        return "locked"
    winerror = getattr(exc, "winerror", None)
    number = getattr(exc, "errno", None)
    if winerror in _LOCK_WINERRORS or (winerror is None and number in _LOCK_ERRNOS):
        return "locked"
    if winerror in _DISK_FULL_WINERRORS or number in _DISK_FULL_ERRNOS:
        return "disk_full"
    if winerror in _UNAVAILABLE_WINERRORS or number in _UNAVAILABLE_ERRNOS:
        return "unavailable"
    if winerror in _DEVICE_WINERRORS or number == errno.EIO:
        return "device_error"
    if winerror in _NAME_WINERRORS or number == errno.ENAMETOOLONG:
        return "invalid_name"
    if isinstance(exc, FileNotFoundError):
        return "missing"
    if isinstance(exc, PermissionError):
        return "access_denied"
    return "io_error"


def is_in_use(exc: BaseException) -> bool:
    return classify_os_error(exc) == "locked"


def extended_path(path: str | os.PathLike[str]) -> str:
    """Return a path Windows accepts beyond the classic 260 character limit."""

    text = os.fspath(path)
    if not IS_WINDOWS or len(text) < 240 or text.startswith(("\\\\?\\", "\\\\.\\")):
        return text
    text = os.path.abspath(text)
    if text.startswith("\\\\"):
        return "\\\\?\\UNC\\" + text[2:]
    return "\\\\?\\" + text


def is_link_like(path: str | os.PathLike[str]) -> bool:
    """Return whether a path is a symlink or, on Windows, a junction or mount point."""

    try:
        info = os.lstat(extended_path(path))
    except (OSError, ValueError):
        return False
    return is_link_stat(info)


def is_link_stat(info: os.stat_result) -> bool:
    return (
        stat.S_ISLNK(info.st_mode)
        or getattr(info, "st_reparse_tag", 0) == _IO_REPARSE_TAG_MOUNT_POINT
    )


def is_internal_name(name: str) -> bool:
    """Return whether LocalSync itself created an item, so it is never synchronized."""

    return name == VERSIONS_DIRECTORY or TEMPORARY_PATTERN.match(name) is not None


# --------------------------------------------------------------------------- Windows API

if IS_WINDOWS:
    from ctypes import wintypes
    import msvcrt

    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _INVALID_HANDLE = wintypes.HANDLE(-1).value

    _GENERIC_READ = 0x80000000
    _FILE_READ_ATTRIBUTES = 0x0080
    _DELETE = 0x00010000
    _SYNCHRONIZE = 0x00100000
    _SHARE_ALL = 0x1 | 0x2 | 0x4
    _OPEN_EXISTING = 3
    _FILE_FLAG_SEQUENTIAL_SCAN = 0x08000000
    _FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    _FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000

    _COPY_FILE_ALLOW_DECRYPTED_DESTINATION = 0x0008
    _COPY_FILE_NO_BUFFERING = 0x1000
    _PROGRESS_CONTINUE = 0
    _PROGRESS_CANCEL = 1

    _FILE_RENAME_INFO_EX = 22
    _RENAME_REPLACE_IF_EXISTS = 0x01
    _RENAME_POSIX_SEMANTICS = 0x02
    _RENAME_IGNORE_READONLY = 0x40

    _FILE_PROCESS_IDS_USING_FILE = 47
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _ES_CONTINUOUS = 0x80000000
    _ES_SYSTEM_REQUIRED = 0x00000001

    _ProgressRoutine = ctypes.WINFUNCTYPE(
        wintypes.DWORD,
        ctypes.c_longlong,
        ctypes.c_longlong,
        ctypes.c_longlong,
        ctypes.c_longlong,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
        wintypes.HANDLE,
        wintypes.LPVOID,
    )

    _kernel32.CreateFileW.restype = wintypes.HANDLE
    _kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.SetFileInformationByHandle.restype = wintypes.BOOL
    _kernel32.SetFileInformationByHandle.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    ]
    _kernel32.CopyFileExW.restype = wintypes.BOOL
    _kernel32.CopyFileExW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        _ProgressRoutine,
        wintypes.LPVOID,
        ctypes.POINTER(wintypes.BOOL),
        wintypes.DWORD,
    ]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.SetThreadExecutionState.restype = wintypes.DWORD
    _kernel32.SetThreadExecutionState.argtypes = [wintypes.DWORD]

    class _RenameInfo(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("RootDirectory", wintypes.HANDLE),
            ("FileNameLength", wintypes.DWORD),
            ("FileName", wintypes.WCHAR * 1),
        ]

    class _FileTime(ctypes.Structure):
        _fields_ = [("Low", wintypes.DWORD), ("High", wintypes.DWORD)]

    class _UniqueProcess(ctypes.Structure):
        _fields_ = [("ProcessId", wintypes.DWORD), ("StartTime", _FileTime)]

    class _ProcessInfo(ctypes.Structure):
        _fields_ = [
            ("Process", _UniqueProcess),
            ("AppName", wintypes.WCHAR * 256),
            ("ServiceShortName", wintypes.WCHAR * 64),
            ("ApplicationType", ctypes.c_int),
            ("AppStatus", wintypes.ULONG),
            ("TSSessionId", wintypes.DWORD),
            ("Restartable", wintypes.BOOL),
        ]

    class _IoStatusBlock(ctypes.Structure):
        _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_void_p)]

    def _windows_error(code: int, path: str | os.PathLike[str]) -> OSError:
        message = ctypes.FormatError(code).strip() or f"Windows error {code}"
        return OSError(None, message, os.fspath(path), code)

    def _open_handle(path: str, access: int, share: int, flags: int) -> int:
        handle = _kernel32.CreateFileW(
            path, access, share, None, _OPEN_EXISTING, flags, None
        )
        if handle == _INVALID_HANDLE:
            raise _windows_error(ctypes.get_last_error(), path)
        return handle

    def _posix_rename(source: str, destination: str) -> int:
        """Rename over a file that may still be open. Return 0 or a Windows error code."""

        try:
            handle = _open_handle(
                extended_path(source),
                _DELETE | _SYNCHRONIZE,
                _SHARE_ALL,
                _FILE_FLAG_BACKUP_SEMANTICS | _FILE_FLAG_OPEN_REPARSE_POINT,
            )
        except OSError as exc:
            return int(getattr(exc, "winerror", 0) or ERROR_ACCESS_DENIED)
        try:
            name = extended_path(os.path.abspath(destination)).encode("utf-16-le")
            offset = _RenameInfo.FileName.offset
            size = offset + len(name) + 2
            buffer = ctypes.create_string_buffer(size)
            info = _RenameInfo.from_buffer(buffer)
            info.RootDirectory = None
            info.FileNameLength = len(name)
            ctypes.memmove(ctypes.addressof(buffer) + offset, name, len(name))
            code = ERROR_INVALID_PARAMETER
            base_flags = _RENAME_REPLACE_IF_EXISTS | _RENAME_POSIX_SEMANTICS
            for flags in (base_flags | _RENAME_IGNORE_READONLY, base_flags):
                info.Flags = flags
                if _kernel32.SetFileInformationByHandle(
                    handle, _FILE_RENAME_INFO_EX, buffer, size
                ):
                    return 0
                code = ctypes.get_last_error()
                if code != ERROR_INVALID_PARAMETER:
                    break
            return code
        finally:
            _kernel32.CloseHandle(handle)

    def _describe_process(process_id: int, service: str = "") -> str:
        if process_id == 4:
            return "Windows itself (usually a network client reading this shared folder)"
        name = _process_name(process_id)
        if service:
            return f"{name}, Windows service {service} (PID {process_id})"
        return f"{name} (PID {process_id})"

    def _process_name(process_id: int) -> str:
        handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, process_id)
        if handle:
            try:
                buffer = ctypes.create_unicode_buffer(1024)
                length = wintypes.DWORD(len(buffer))
                if _kernel32.QueryFullProcessImageNameW(
                    handle, 0, buffer, ctypes.byref(length)
                ):
                    return os.path.basename(buffer.value)
            finally:
                _kernel32.CloseHandle(handle)
        return "an unidentified program"

    def _restart_manager_owners(path: str) -> list[tuple[int, str]]:
        try:
            manager = ctypes.WinDLL("rstrtmgr")
        except OSError:
            return []
        session = wintypes.DWORD()
        key = ctypes.create_unicode_buffer(33)
        if manager.RmStartSession(ctypes.byref(session), 0, key):
            return []
        try:
            resources = (wintypes.LPCWSTR * 1)(path)
            if manager.RmRegisterResources(session, 1, resources, 0, None, 0, None):
                return []
            needed = wintypes.UINT(0)
            count = wintypes.UINT(0)
            reasons = wintypes.DWORD(0)
            manager.RmGetList(
                session, ctypes.byref(needed), ctypes.byref(count), None, ctypes.byref(reasons)
            )
            if not needed.value:
                return []
            # Leave room for programs that open the file between the two calls.
            entries = (_ProcessInfo * (needed.value + 4))()
            count = wintypes.UINT(len(entries))
            if manager.RmGetList(
                session, ctypes.byref(needed), ctypes.byref(count), entries, ctypes.byref(reasons)
            ):
                return []
            return [
                (int(entry.Process.ProcessId), str(entry.ServiceShortName))
                for entry in entries[: count.value]
            ]
        finally:
            manager.RmEndSession(session)

    def _handle_owner_ids(path: str) -> list[int]:
        """Ask the filesystem which processes use a file, including Windows itself."""

        try:
            handle = _open_handle(
                extended_path(path), _FILE_READ_ATTRIBUTES, _SHARE_ALL, _FILE_FLAG_BACKUP_SEMANTICS
            )
        except OSError:
            return []
        try:
            query = ctypes.WinDLL("ntdll").NtQueryInformationFile
            query.restype = ctypes.c_long
            query.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_IoStatusBlock),
                wintypes.LPVOID,
                wintypes.ULONG,
                ctypes.c_int,
            ]
            # A 32-bit count padded to pointer size, followed by pointer-sized process IDs.
            buffer = (ctypes.c_size_t * 257)()
            status = _IoStatusBlock()
            if query(
                handle,
                ctypes.byref(status),
                buffer,
                ctypes.sizeof(buffer),
                _FILE_PROCESS_IDS_USING_FILE,
            ):
                return []
            total = ctypes.c_uint32.from_buffer(buffer).value
            return [int(value) for value in buffer[1 : 1 + min(total, len(buffer) - 1)]]
        except (AttributeError, OSError):
            return []
        finally:
            _kernel32.CloseHandle(handle)


def lock_owners(path: str | os.PathLike[str]) -> list[str]:
    """Describe the programs that currently have a file open. Best effort, never raises."""

    if not IS_WINDOWS:
        return []
    text = os.path.abspath(os.fspath(path))
    owners: dict[int, str] = {}
    try:
        for process_id, service in _restart_manager_owners(text):
            owners[process_id] = _describe_process(process_id, service)
        for process_id in _handle_owner_ids(text):
            if process_id not in owners and process_id != os.getpid():
                owners[process_id] = _describe_process(process_id)
    except Exception:  # Diagnostics must never turn into a second failure.
        logger.debug("Could not identify the programs using %s", text, exc_info=True)
    return list(owners.values())


# --------------------------------------------------------------------------- basic changes


def _make_writable(path: str) -> bool:
    """Clear the Windows read-only attribute. Return whether anything changed."""

    if not IS_WINDOWS:
        return False
    try:
        if os.stat(path).st_mode & stat.S_IWRITE:
            return False
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        return True
    except OSError:
        return False


def replace_file(source: str | os.PathLike[str], destination: str | os.PathLike[str]) -> None:
    """Atomically move a file over another one, even when the old one is still open.

    Raises ``FileInUseError`` when another program blocks the change, so callers can
    wait and try again. Every other ``OSError`` is a real problem.
    """

    source_text = extended_path(source)
    destination_text = extended_path(destination)
    try:
        os.replace(source_text, destination_text)
        return
    except OSError as exc:
        if not IS_WINDOWS:
            raise
        blocked = exc
    if getattr(blocked, "winerror", None) != ERROR_ACCESS_DENIED and not is_in_use(blocked):
        raise blocked

    # MoveFileEx refuses to replace an open file no matter how it was opened. POSIX
    # semantics only fail when the other program explicitly forbids it, and then
    # they report a sharing violation instead of a misleading "access denied".
    code = _posix_rename(source_text, destination_text)
    if code == 0:
        return
    if code == ERROR_ACCESS_DENIED and _make_writable(destination_text):
        try:
            os.replace(source_text, destination_text)
            return
        except OSError as exc:
            os.chmod(destination_text, stat.S_IREAD)
            if is_in_use(exc):
                code = ERROR_SHARING_VIOLATION
    if code in _LOCK_WINERRORS or is_in_use(blocked) or lock_owners(destination):
        raise FileInUseError(
            errno.EACCES,
            "The file is open in another program",
            os.fspath(destination),
            ERROR_SHARING_VIOLATION,
        ) from blocked
    raise blocked


def remove_file(path: str | os.PathLike[str]) -> None:
    text = extended_path(path)
    try:
        os.unlink(text)
    except PermissionError:
        if not _make_writable(text):
            raise
        os.unlink(text)


def remove_directory(path: str | os.PathLike[str]) -> None:
    text = extended_path(path)
    try:
        os.rmdir(text)
    except PermissionError:
        if not _make_writable(text):
            raise
        os.rmdir(text)


def remove_quietly(path: str | os.PathLike[str]) -> bool:
    """Delete a file LocalSync created itself. Return whether it is gone."""

    try:
        remove_file(path)
    except FileNotFoundError:
        pass
    except OSError as exc:
        logger.warning("Could not remove the temporary file %s: %s", path, exc)
        return False
    return True


def free_bytes(path: str | os.PathLike[str]) -> int | None:
    """Return the free space available to this account, or None when unknown."""

    try:
        return shutil.disk_usage(os.fspath(path)).free
    except OSError:
        return None


# --------------------------------------------------------------------------- reading and copying


def open_shared(path: str | os.PathLike[str]) -> BinaryIO:
    """Open a file for reading without stopping other programs from changing it."""

    if not IS_WINDOWS:
        return open(path, "rb", buffering=0)
    handle = _open_handle(
        extended_path(path), _GENERIC_READ, _SHARE_ALL, _FILE_FLAG_SEQUENTIAL_SCAN
    )
    try:
        descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except OSError:
        _kernel32.CloseHandle(handle)
        raise
    return os.fdopen(descriptor, "rb", buffering=0)


def _read_block(handle: BinaryIO, size: int) -> bytes:
    """Read until the block is full or the file ends."""

    first = handle.read(size) or b""
    if not first or len(first) == size:
        return first
    parts = [first]
    remaining = size - len(first)
    while remaining:
        part = handle.read(remaining)
        if not part:
            break
        parts.append(part)
        remaining -= len(part)
    return b"".join(parts)


def hash_file(path: str | os.PathLike[str]) -> bytes:
    digest = hashlib.blake2b(digest_size=20)
    with open_shared(path) as handle:
        while block := _read_block(handle, 1024 * 1024):
            digest.update(block)
    return digest.digest()


def files_match(
    left: str | os.PathLike[str],
    right: str | os.PathLike[str],
    *,
    cancel: CancelToken | None = None,
    progress: Callable[[int], None] | None = None,
) -> bool:
    """Compare two files byte for byte."""

    done = 0
    with open_shared(left) as left_handle, open_shared(right) as right_handle:
        while True:
            if cancel is not None:
                cancel.raise_if_cancelled()
            left_block = _read_block(left_handle, COPY_CHUNK_BYTES)
            right_block = _read_block(right_handle, COPY_CHUNK_BYTES)
            if left_block != right_block:
                return False
            if not left_block:
                return True
            done += len(left_block)
            if progress is not None:
                progress(done)


def flush_file(path: str | os.PathLike[str]) -> None:
    """Force a finished copy out of the memory cache and onto the disk."""

    text = extended_path(path)
    if not IS_WINDOWS:
        # Reading rights are enough here, so read-only copies can be flushed as well.
        descriptor = os.open(text, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return
    was_read_only = _make_writable(text)
    try:
        with open(text, "r+b", buffering=0) as handle:
            os.fsync(handle.fileno())
    finally:
        if was_read_only:
            os.chmod(text, stat.S_IREAD)


def _copy_windows(
    source: str,
    destination: str,
    size: int,
    progress: Callable[[int], None] | None,
    cancel: CancelToken | None,
) -> None:
    raised: list[BaseException] = []

    def routine(_total, transferred, *_details) -> int:
        try:
            if cancel is not None and cancel.cancelled:
                return _PROGRESS_CANCEL
            if progress is not None:
                progress(int(transferred))
            return _PROGRESS_CONTINUE
        except BaseException as exc:  # ctypes would otherwise swallow it silently.
            raised.append(exc)
            return _PROGRESS_CANCEL

    callback = _ProgressRoutine(routine)
    options = [_COPY_FILE_ALLOW_DECRYPTED_DESTINATION]
    if size >= UNBUFFERED_COPY_BYTES:
        options.insert(0, _COPY_FILE_ALLOW_DECRYPTED_DESTINATION | _COPY_FILE_NO_BUFFERING)
    for index, flags in enumerate(options):
        if _kernel32.CopyFileExW(
            extended_path(source), extended_path(destination), callback, None, None, flags
        ):
            return
        code = ctypes.get_last_error()
        if raised:
            raise raised[0]
        if cancel is not None and cancel.cancelled:
            raise SyncCancelled(cancel.reason or "user")
        unsupported = code in {ERROR_INVALID_FUNCTION, ERROR_NOT_SUPPORTED, ERROR_INVALID_PARAMETER}
        if unsupported and index + 1 < len(options):
            continue
        raise _windows_error(code, source)


def _copy_portable(
    source: str,
    destination: str,
    progress: Callable[[int], None] | None,
    cancel: CancelToken | None,
) -> None:
    buffer = bytearray(COPY_CHUNK_BYTES)
    view = memoryview(buffer)
    done = 0
    with open(source, "rb", buffering=0) as reader, open(destination, "wb", buffering=0) as writer:
        while count := reader.readinto(buffer):
            if cancel is not None:
                cancel.raise_if_cancelled()
            written = 0
            while written < count:
                written += writer.write(view[written:count])
            done += count
            if progress is not None:
                progress(done)
    shutil.copystat(source, destination)


def copy_file(
    source: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    progress: Callable[[int], None] | None = None,
    cancel: CancelToken | None = None,
) -> int:
    """Copy contents, timestamps, and attributes. Return the size that was written."""

    source_text = os.fspath(source)
    destination_text = os.fspath(destination)
    size = os.stat(extended_path(source_text)).st_size
    if IS_WINDOWS:
        _copy_windows(source_text, destination_text, size, progress, cancel)
    else:
        _copy_portable(source_text, destination_text, progress, cancel)
    written = os.stat(extended_path(destination_text)).st_size
    if written >= FLUSH_FILE_BYTES:
        flush_file(destination_text)
    return written


# --------------------------------------------------------------------------- temporary files

_temporary_guard = threading.Lock()
_active_temporaries: set[str] = set()
_instance_prefix = ""


def set_instance_identity(identity: str) -> None:
    """Give this installation a stable mark so it can recognise its own leftovers."""

    global _instance_prefix
    _instance_prefix = hashlib.blake2b(identity.encode("utf-8"), digest_size=4).hexdigest()


def _current_instance_prefix() -> str:
    if not _instance_prefix:
        set_instance_identity(f"{platform.node()}|{Path(__file__).resolve().parent}")
    return _instance_prefix


def _temporary_key(path: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def new_temporary(destination: str | os.PathLike[str]) -> Path:
    """Reserve a unique sibling name that no scan, copy, or mirror will ever touch."""

    target = Path(destination)
    token = _current_instance_prefix() + uuid4().hex[8:]
    # Keep the whole name below the 255 character limit of common filesystems.
    temporary = target.with_name(f".{target.name[:180]}.localsync-{token}.tmp")
    with _temporary_guard:
        _active_temporaries.add(_temporary_key(temporary))
    return temporary


def release_temporary(path: str | os.PathLike[str]) -> None:
    with _temporary_guard:
        _active_temporaries.discard(_temporary_key(path))


def discard_temporary(path: str | os.PathLike[str]) -> None:
    """Delete an unfinished copy and forget about it."""

    remove_quietly(path)
    release_temporary(path)


def is_stale_temporary(path: str | os.PathLike[str], now: float | None = None) -> bool:
    """Return whether an unfinished copy was abandoned by a crash or a power cut."""

    match = TEMPORARY_PATTERN.match(os.path.basename(os.fspath(path)))
    if match is None:
        return False
    with _temporary_guard:
        if _temporary_key(path) in _active_temporaries:
            return False
    if match.group(1).startswith(_current_instance_prefix()):
        return True
    # Possibly another computer writing to the same share, so only trust its age.
    try:
        info = os.stat(extended_path(path))
    except OSError:
        return False
    created = getattr(info, "st_birthtime", info.st_ctime)
    return (now or time.time()) - created > FOREIGN_TEMPORARY_MAX_AGE_SECONDS


def remove_stale_temporaries(paths: Iterable[str | os.PathLike[str]]) -> tuple[int, int]:
    """Clean up abandoned copies. Return how many files and bytes were removed."""

    removed = 0
    reclaimed = 0
    for path in paths:
        if not is_stale_temporary(path):
            continue
        try:
            size = os.stat(extended_path(path)).st_size
        except OSError:
            continue
        if remove_quietly(path):
            removed += 1
            reclaimed += size
    return removed, reclaimed


@contextmanager
def keep_system_awake() -> Iterator[None]:
    """Stop Windows from going to sleep in the middle of a backup."""

    if not IS_WINDOWS:
        yield
        return
    _kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED)
    try:
        yield
    finally:
        _kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
