"""Operating-system-aware protection for locally stored remote credentials."""

from __future__ import annotations

import base64
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import threading

from cryptography.fernet import Fernet, InvalidToken


class SecretStoreError(Exception):
    """Raised when a saved credential cannot be protected or recovered."""


_portable_key_lock = threading.Lock()


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data)
    return (
        _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))),
        buffer,
    )


def _portable_key_path() -> Path:
    configured = os.environ.get("LOCALSYNC_SECRET_KEY_PATH")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(__file__).resolve().parent.parent / "data" / "localsync-secret.key"


def _portable_cipher() -> Fernet:
    key_path = _portable_key_path()
    with _portable_key_lock:
        try:
            key_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            try:
                descriptor = os.open(
                    key_path,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    0o600,
                )
            except FileExistsError:
                pass
            else:
                with os.fdopen(descriptor, "wb") as key_file:
                    key_file.write(Fernet.generate_key())
                    key_file.flush()
                    os.fsync(key_file.fileno())
            if os.name != "nt":
                os.chmod(key_path, 0o600)
            return Fernet(key_path.read_bytes().strip())
        except (OSError, ValueError) as exc:
            raise SecretStoreError(
                f"LocalSync could not open its credential key: {key_path}"
            ) from exc


def _protect_portable(raw: bytes) -> str:
    return "fernet:" + _portable_cipher().encrypt(raw).decode("ascii")


def _unprotect_portable(value: str) -> str:
    try:
        return _portable_cipher().decrypt(value[len("fernet:") :].encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
        raise SecretStoreError(
            "The saved remote credential cannot be decrypted with this installation key."
        ) from exc


def protect_secret(value: str) -> str:
    if not value:
        return ""
    raw = value.encode("utf-8")
    if os.name != "nt":
        return _protect_portable(raw)
    input_blob, input_buffer = _blob(raw)
    entropy_blob, entropy_buffer = _blob(b"LocalSync remote credentials v1")
    output_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptProtectData(
        ctypes.byref(input_blob),
        "LocalSync",
        ctypes.byref(entropy_blob),
        None,
        None,
        0x1,
        ctypes.byref(output_blob),
    ):
        raise SecretStoreError("Windows could not protect the remote credential.")
    try:
        protected = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        return "dpapi:" + base64.b64encode(protected).decode("ascii")
    finally:
        kernel32.LocalFree(output_blob.pbData)
        del input_buffer, entropy_buffer


def unprotect_secret(value: str) -> str:
    if not value:
        return ""
    if value.startswith("fernet:"):
        return _unprotect_portable(value)
    # Compatibility with credentials saved by older non-Windows builds. They
    # are re-encrypted with Fernet the next time the profile secret is changed.
    if value.startswith("plain:"):
        try:
            return base64.b64decode(value[6:]).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise SecretStoreError("The saved remote credential is unreadable.") from exc
    if not value.startswith("dpapi:") or os.name != "nt":
        raise SecretStoreError("The saved remote credential is not compatible with this account.")
    try:
        protected = base64.b64decode(value[6:])
    except ValueError as exc:
        raise SecretStoreError("The saved remote credential is unreadable.") from exc
    input_blob, input_buffer = _blob(protected)
    entropy_blob, entropy_buffer = _blob(b"LocalSync remote credentials v1")
    output_blob = _DataBlob()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptUnprotectData(
        ctypes.byref(input_blob),
        None,
        ctypes.byref(entropy_blob),
        None,
        None,
        0x1,
        ctypes.byref(output_blob),
    ):
        raise SecretStoreError(
            "Windows could not decrypt the remote credential for this account."
        )
    try:
        return ctypes.string_at(output_blob.pbData, output_blob.cbData).decode("utf-8")
    finally:
        kernel32.LocalFree(output_blob.pbData)
        del input_buffer, entropy_buffer
