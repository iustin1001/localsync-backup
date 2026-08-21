"""Pinned-host-key SFTP planning and execution for one-way backup targets."""

from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import os
import posixpath
from pathlib import Path, PurePosixPath
import socket
import stat
import time
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import paramiko

from .sync_engine import (
    DirectorySnapshot,
    SyncError,
    SyncOperation,
    SyncPlan,
    _check_deadline,
    _ensure_no_linked_parent,
    _matches_exclusion,
    snapshot,
)


def normalize_remote_path(path_text: str) -> str:
    value = path_text.strip().replace("\\", "/")
    if not value.startswith("/"):
        raise SyncError("An SFTP destination path must be absolute and start with '/'.")
    normalized = posixpath.normpath(value)
    if normalized == "/" or any(part == ".." for part in PurePosixPath(normalized).parts):
        if normalized == "/":
            return normalized
        raise SyncError("An SFTP destination path cannot contain '..'.")
    return normalized


def make_sftp_uri(endpoint_id: int, remote_path: str) -> str:
    return f"sftp://{endpoint_id}{normalize_remote_path(remote_path)}"


def parse_sftp_uri(value: str) -> tuple[int, str] | None:
    parsed = urlparse(value)
    if parsed.scheme.casefold() != "sftp":
        return None
    try:
        endpoint_id = int(parsed.netloc)
    except ValueError as exc:
        raise SyncError("The SFTP destination refers to an invalid endpoint.") from exc
    if endpoint_id <= 0:
        raise SyncError("The SFTP endpoint ID must be positive.")
    return endpoint_id, normalize_remote_path(parsed.path)


def host_key_fingerprint(key: paramiko.PKey) -> str:
    digest = hashlib.sha256(key.asbytes()).digest()
    return "SHA256:" + base64.b64encode(digest).decode("ascii").rstrip("=")


def probe_host_key(host: str, port: int, timeout: int = 10) -> dict[str, str]:
    transport: paramiko.Transport | None = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        transport = paramiko.Transport(sock)
        transport.start_client(timeout=timeout)
        key = transport.get_remote_server_key()
        return {"fingerprint": host_key_fingerprint(key), "key_type": key.get_name()}
    except (OSError, paramiko.SSHException) as exc:
        raise SyncError(f"Could not read the SFTP server host key: {exc}") from exc
    finally:
        if transport is not None:
            transport.close()


class _PinnedFingerprintPolicy(paramiko.MissingHostKeyPolicy):
    def __init__(self, expected: str):
        self.expected = expected.strip()

    def missing_host_key(self, client, hostname, key):
        actual = host_key_fingerprint(key)
        if not self.expected:
            raise paramiko.SSHException(
                f"The SFTP host key is not trusted. Verify and save fingerprint {actual}."
            )
        if actual.casefold() != self.expected.casefold():
            raise paramiko.SSHException(
                f"SFTP host key mismatch. Expected {self.expected}, received {actual}."
            )


def connect_sftp(endpoint: dict[str, Any]) -> tuple[paramiko.SSHClient, paramiko.SFTPClient]:
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(
        _PinnedFingerprintPolicy(str(endpoint.get("host_key_fingerprint") or ""))
    )
    auth_type = endpoint.get("auth_type", "password")
    try:
        client.connect(
            hostname=endpoint["host"],
            port=int(endpoint.get("port", 22)),
            username=endpoint["username"],
            password=endpoint.get("password") if auth_type == "password" else None,
            key_filename=endpoint.get("private_key_path") if auth_type == "private_key" else None,
            passphrase=(
                endpoint.get("private_key_passphrase") if auth_type == "private_key" else None
            ),
            allow_agent=auth_type == "agent",
            look_for_keys=auth_type == "agent",
            timeout=int(endpoint.get("timeout_seconds", 15)),
            banner_timeout=int(endpoint.get("timeout_seconds", 15)),
            auth_timeout=int(endpoint.get("timeout_seconds", 15)),
        )
        return client, client.open_sftp()
    except (OSError, paramiko.SSHException) as exc:
        client.close()
        raise SyncError(
            f"Could not connect to SFTP endpoint '{endpoint.get('name', endpoint['host'])}': {exc}"
        ) from exc


def test_sftp_connection(endpoint: dict[str, Any], remote_path: str | None = None) -> dict[str, Any]:
    client, sftp = connect_sftp(endpoint)
    try:
        target = normalize_remote_path(remote_path) if remote_path else sftp.normalize(".")
        attributes = sftp.stat(target)
        if not stat.S_ISDIR(attributes.st_mode):
            raise SyncError(f"The SFTP path is not a directory: {target}")
        return {"connected": True, "path": target, "server_version": client.get_transport().remote_version}
    except OSError as exc:
        raise SyncError(f"Could not access the SFTP directory: {exc}") from exc
    finally:
        sftp.close()
        client.close()


@dataclass
class RemoteDirectorySnapshot:
    files: dict[str, paramiko.SFTPAttributes] = field(default_factory=dict)
    directories: set[str] = field(default_factory=set)


def _remote_snapshot(
    sftp: paramiko.SFTPClient,
    root: str,
    exclusions: list[str],
    deadline: float | None,
) -> RemoteDirectorySnapshot:
    result = RemoteDirectorySnapshot()

    def walk(current: str, relative_parent: str = "") -> None:
        _check_deadline(deadline)
        try:
            entries = sftp.listdir_attr(current)
        except FileNotFoundError:
            if not relative_parent:
                return
            raise
        for entry in entries:
            _check_deadline(deadline)
            relative = posixpath.join(relative_parent, entry.filename) if relative_parent else entry.filename
            if _matches_exclusion(relative, exclusions) or stat.S_ISLNK(entry.st_mode):
                continue
            absolute = posixpath.join(current, entry.filename)
            if stat.S_ISDIR(entry.st_mode):
                result.directories.add(relative)
                walk(absolute, relative)
            elif stat.S_ISREG(entry.st_mode):
                result.files[relative] = entry

    walk(root)
    return result


def plan_sftp_one_way(
    source_root: Path,
    endpoint: dict[str, Any],
    remote_root: str,
    *,
    target_id: int,
    delete_extras: bool = False,
    exclusions: list[str] | None = None,
    deadline: float | None = None,
    source_snapshot: DirectorySnapshot | None = None,
) -> SyncPlan:
    exclusions = exclusions or []
    remote_root = normalize_remote_path(remote_root)
    source = source_snapshot or snapshot(source_root, exclusions, deadline=deadline)
    client, sftp = connect_sftp(endpoint)
    try:
        remote = _remote_snapshot(sftp, remote_root, exclusions, deadline)
    except OSError as exc:
        raise SyncError(f"Could not scan SFTP destination {remote_root}: {exc}") from exc
    finally:
        sftp.close()
        client.close()

    type_conflicts = (set(source.files) & remote.directories) | (
        source.directories & set(remote.files)
    )
    if type_conflicts:
        relative = sorted(type_conflicts)[0]
        raise SyncError(f"SFTP file/folder type conflict at '{relative}'.")

    plan = SyncPlan(remote_contexts={target_id: {"endpoint": endpoint, "root": remote_root}})
    for relative in sorted(source.directories - remote.directories):
        remote_path = posixpath.join(remote_root, relative)
        plan.operations.append(
            SyncOperation(
                "mkdir",
                relative,
                destination=make_sftp_uri(endpoint["id"], remote_path),
                reason="missing remote directory",
                transport="sftp",
                target_id=target_id,
                remote_path=remote_path,
            )
        )
    for relative, source_file in sorted(source.files.items()):
        remote_file = remote.files.get(relative)
        changed = remote_file is None or remote_file.st_size != source_file.size
        if remote_file is not None and not changed:
            changed = abs(int(remote_file.st_mtime) - int(source_file.mtime_ns // 1_000_000_000)) > 1
        if changed:
            remote_path = posixpath.join(remote_root, relative)
            plan.operations.append(
                SyncOperation(
                    "copy",
                    relative,
                    source=str(source_file.path),
                    destination=make_sftp_uri(endpoint["id"], remote_path),
                    size=source_file.size,
                    reason="new remote file" if remote_file is None else "remote file differs",
                    transport="sftp",
                    target_id=target_id,
                    remote_path=remote_path,
                )
            )
    if delete_extras:
        for relative in sorted(set(remote.files) - set(source.files)):
            remote_path = posixpath.join(remote_root, relative)
            plan.operations.append(
                SyncOperation(
                    "delete_file",
                    relative,
                    destination=make_sftp_uri(endpoint["id"], remote_path),
                    size=int(remote.files[relative].st_size),
                    reason="not present in source",
                    transport="sftp",
                    target_id=target_id,
                    remote_path=remote_path,
                )
            )
        for relative in sorted(
            remote.directories - source.directories,
            key=lambda value: (-value.count("/"), value),
        ):
            remote_path = posixpath.join(remote_root, relative)
            plan.operations.append(
                SyncOperation(
                    "delete_dir",
                    relative,
                    destination=make_sftp_uri(endpoint["id"], remote_path),
                    reason="not present in source",
                    transport="sftp",
                    target_id=target_id,
                    remote_path=remote_path,
                )
            )
    return plan


def plan_sftp_to_many(
    endpoint: dict[str, Any],
    remote_root: str,
    destination_roots: list[Path],
    *,
    target_id: int,
    delete_extras: bool = False,
    exclusions: list[str] | None = None,
    deadline: float | None = None,
) -> SyncPlan:
    """Plan one pinned SFTP source into one or more local destinations."""

    exclusions = exclusions or []
    remote_root = normalize_remote_path(remote_root)
    client, sftp = connect_sftp(endpoint)
    try:
        try:
            root_attributes = sftp.stat(remote_root)
        except FileNotFoundError as exc:
            raise SyncError(f"The SFTP source directory does not exist: {remote_root}") from exc
        if not stat.S_ISDIR(root_attributes.st_mode):
            raise SyncError(f"The SFTP source path is not a directory: {remote_root}")
        remote = _remote_snapshot(sftp, remote_root, exclusions, deadline)
    except OSError as exc:
        raise SyncError(f"Could not scan SFTP source {remote_root}: {exc}") from exc
    finally:
        sftp.close()
        client.close()

    plan = SyncPlan(remote_contexts={target_id: {"endpoint": endpoint, "root": remote_root}})
    for destination_root in destination_roots:
        local = snapshot(destination_root, exclusions, deadline=deadline)
        type_conflicts = (set(remote.files) & local.directories) | (
            remote.directories & set(local.files)
        )
        if type_conflicts:
            relative = sorted(type_conflicts)[0]
            raise SyncError(f"SFTP file/folder type conflict at '{relative}'.")

        for relative in sorted(remote.directories - local.directories):
            plan.operations.append(
                SyncOperation(
                    "mkdir",
                    relative,
                    destination=str(destination_root / relative),
                    reason="missing local directory",
                )
            )
        for relative, remote_file in sorted(remote.files.items()):
            local_file = local.files.get(relative)
            changed = local_file is None or local_file.size != int(remote_file.st_size)
            if local_file is not None and not changed:
                changed = abs(int(remote_file.st_mtime) - int(local_file.mtime_ns // 1_000_000_000)) > 1
            if changed:
                remote_path = posixpath.join(remote_root, relative)
                plan.operations.append(
                    SyncOperation(
                        "copy",
                        relative,
                        source=make_sftp_uri(endpoint["id"], remote_path),
                        destination=str(destination_root / relative),
                        size=int(remote_file.st_size),
                        reason="new local file" if local_file is None else "remote source differs",
                        transport="sftp",
                        target_id=target_id,
                        remote_path=remote_path,
                    )
                )
        if delete_extras:
            for relative in sorted(set(local.files) - set(remote.files)):
                local_file = local.files[relative]
                plan.operations.append(
                    SyncOperation(
                        "delete_file",
                        relative,
                        destination=str(local_file.path),
                        size=local_file.size,
                        reason="not present in SFTP source",
                    )
                )
            for relative in sorted(
                local.directories - remote.directories,
                key=lambda value: (-value.count("/"), value),
            ):
                plan.operations.append(
                    SyncOperation(
                        "delete_dir",
                        relative,
                        destination=str(destination_root / relative),
                        reason="not present in SFTP source",
                    )
                )
    return plan


class SFTPExecutionPool:
    def __init__(self, contexts: dict[int, dict[str, object]]):
        self.contexts = contexts
        self.connections: dict[int, tuple[paramiko.SSHClient, paramiko.SFTPClient]] = {}

    def close(self) -> None:
        for client, sftp in self.connections.values():
            try:
                sftp.close()
            finally:
                client.close()
        self.connections.clear()

    def _connection(self, target_id: int) -> tuple[paramiko.SSHClient, paramiko.SFTPClient]:
        if target_id not in self.connections:
            context = self.contexts.get(target_id)
            if not context:
                raise SyncError("The SFTP execution context is missing.")
            self.connections[target_id] = connect_sftp(context["endpoint"])
        return self.connections[target_id]

    def _discard(self, target_id: int) -> None:
        connection = self.connections.pop(target_id, None)
        if connection:
            connection[1].close()
            connection[0].close()

    @staticmethod
    def _mkdir_p(sftp: paramiko.SFTPClient, path: str) -> None:
        current = "/" if path.startswith("/") else ""
        for part in PurePosixPath(path).parts:
            if part == "/":
                continue
            current = posixpath.join(current, part)
            try:
                attributes = sftp.stat(current)
                if not stat.S_ISDIR(attributes.st_mode):
                    raise SyncError(f"Remote path component is not a directory: {current}")
            except FileNotFoundError:
                sftp.mkdir(current)

    def execute(self, operation: SyncOperation) -> tuple[bool, list[str]]:
        if operation.target_id is None or not operation.remote_path:
            raise SyncError("The SFTP operation is incomplete.")
        context = self.contexts[operation.target_id]
        retries = int(context["endpoint"].get("max_retries", 2))
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return self._execute_once(operation)
            except (OSError, EOFError, paramiko.SSHException) as exc:
                last_error = exc
                self._discard(operation.target_id)
                if attempt < retries:
                    time.sleep(min(2**attempt, 4))
        raise SyncError(
            f"SFTP {operation.action} failed for '{operation.relative_path}' after {retries + 1} attempt(s): {last_error}"
        )

    def _execute_once(self, operation: SyncOperation) -> tuple[bool, list[str]]:
        assert operation.target_id is not None and operation.remote_path
        _, sftp = self._connection(operation.target_id)
        remote_path = operation.remote_path
        warnings: list[str] = []
        if operation.action == "mkdir":
            try:
                sftp.stat(remote_path)
                return False, warnings
            except FileNotFoundError:
                self._mkdir_p(sftp, remote_path)
                return True, warnings
        if operation.action == "copy":
            assert operation.source is not None
            if parse_sftp_uri(operation.source):
                destination = Path(operation.destination or "")
                _ensure_no_linked_parent(destination)
                destination.parent.mkdir(parents=True, exist_ok=True)
                temporary = destination.with_name(
                    f".{destination.name}.localsync-{uuid4().hex}.tmp"
                )
                started = time.monotonic()
                limit_kbps = int(
                    self.contexts[operation.target_id]["endpoint"].get(
                        "bandwidth_limit_kbps", 0
                    )
                )

                def throttle_download(transferred: int, _total: int) -> None:
                    if limit_kbps <= 0:
                        return
                    expected = transferred / (limit_kbps * 1024)
                    delay = expected - (time.monotonic() - started)
                    if delay > 0:
                        time.sleep(min(delay, 1))

                try:
                    attributes = sftp.stat(remote_path)
                    if stat.S_ISLNK(attributes.st_mode) or not stat.S_ISREG(attributes.st_mode):
                        return False, [f"Skipped non-regular remote file: {remote_path}"]
                    sftp.get(remote_path, str(temporary), callback=throttle_download)
                    os.utime(
                        temporary,
                        (float(attributes.st_atime), float(attributes.st_mtime)),
                    )
                    os.replace(temporary, destination)
                finally:
                    temporary.unlink(missing_ok=True)
                return True, warnings
            source = Path(operation.source)
            if not source.is_file() or source.is_symlink():
                return False, [f"Transient source was unavailable and will be retried: {source}"]
            self._mkdir_p(sftp, posixpath.dirname(remote_path))
            temporary = posixpath.join(
                posixpath.dirname(remote_path),
                f".{posixpath.basename(remote_path)}.localsync-{uuid4().hex}.tmp",
            )
            started = time.monotonic()
            limit_kbps = int(
                self.contexts[operation.target_id]["endpoint"].get("bandwidth_limit_kbps", 0)
            )

            def throttle(transferred: int, _total: int) -> None:
                if limit_kbps <= 0:
                    return
                expected = transferred / (limit_kbps * 1024)
                delay = expected - (time.monotonic() - started)
                if delay > 0:
                    time.sleep(min(delay, 1))

            try:
                sftp.put(str(source), temporary, callback=throttle, confirm=True)
                source_stat = source.stat()
                sftp.utime(temporary, (source_stat.st_atime, source_stat.st_mtime))
                try:
                    sftp.posix_rename(temporary, remote_path)
                except (OSError, IOError):
                    try:
                        sftp.remove(remote_path)
                    except FileNotFoundError:
                        pass
                    sftp.rename(temporary, remote_path)
                    warnings.append(
                        f"The SFTP server lacks atomic overwrite support for {operation.relative_path}."
                    )
            finally:
                try:
                    sftp.remove(temporary)
                except (FileNotFoundError, OSError):
                    pass
            return True, warnings
        try:
            attributes = sftp.lstat(remote_path)
        except FileNotFoundError:
            return False, warnings
        if stat.S_ISLNK(attributes.st_mode):
            return False, [f"Skipped remote symbolic link: {remote_path}"]
        if operation.action == "delete_file":
            sftp.remove(remote_path)
            return True, warnings
        if operation.action == "delete_dir":
            try:
                sftp.rmdir(remote_path)
                return True, warnings
            except OSError:
                return False, [f"Remote directory was not empty and was kept: {remote_path}"]
        raise SyncError(f"Unsupported SFTP action: {operation.action}")
