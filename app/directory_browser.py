"""Cross-platform browsing of directories available to the LocalSync server."""

from __future__ import annotations

import os
from pathlib import Path


MAX_DIRECTORY_ENTRIES = 1000


class DirectoryBrowserError(Exception):
    """Raised when a requested server directory cannot be browsed."""


def _windows_roots() -> list[dict[str, str]]:
    """Return drive roots without probing each drive or mapped share."""

    try:
        import ctypes

        mask = int(ctypes.windll.kernel32.GetLogicalDrives())
    except (AttributeError, OSError, ValueError):
        mask = 0

    roots: list[dict[str, str]] = []
    for index, letter in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ"):
        if mask & (1 << index):
            path = f"{letter}:\\"
            roots.append({"name": path, "path": path})
    return roots


def directory_roots() -> list[dict[str, str]]:
    """Return filesystem entry points for the server operating system."""

    if os.name == "nt":
        roots = _windows_roots()
        if roots:
            return roots
        anchor = Path.cwd().anchor or "C:\\"
        return [{"name": anchor, "path": anchor}]
    return [{"name": "/", "path": "/"}]


def _resolve_directory(raw_path: str) -> Path:
    expanded = os.path.expandvars(os.path.expanduser(raw_path.strip()))
    if not expanded:
        raise DirectoryBrowserError("Enter a directory path on the LocalSync server.")

    candidate = Path(expanded)
    if not candidate.is_absolute():
        raise DirectoryBrowserError("The server directory path must be absolute.")
    try:
        resolved = candidate.resolve(strict=True)
    except FileNotFoundError as exc:
        raise DirectoryBrowserError("That directory does not exist on the LocalSync server.") from exc
    except PermissionError as exc:
        raise DirectoryBrowserError(
            "The LocalSync service account cannot access that directory."
        ) from exc
    except OSError as exc:
        raise DirectoryBrowserError(f"The server directory could not be opened: {exc}") from exc

    if not resolved.is_dir():
        raise DirectoryBrowserError("The selected server path is not a directory.")
    return resolved


def browse_directories(raw_path: str | None = None) -> dict[str, object]:
    """List child directories without returning files or file contents."""

    roots = directory_roots()
    if raw_path is None and os.name == "nt":
        return {
            "current_path": None,
            "parent_path": None,
            "root_view": True,
            "entries": roots,
            "truncated": False,
        }

    current = _resolve_directory(raw_path or roots[0]["path"])
    parent = current.parent
    parent_path = None if parent == current else str(parent)
    entries: list[dict[str, str]] = []
    truncated = False

    try:
        with os.scandir(current) as iterator:
            for entry in iterator:
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                if len(entries) >= MAX_DIRECTORY_ENTRIES:
                    truncated = True
                    break
                entries.append({"name": entry.name, "path": str(Path(entry.path).resolve())})
    except PermissionError as exc:
        raise DirectoryBrowserError(
            "The LocalSync service account cannot list that directory."
        ) from exc
    except OSError as exc:
        raise DirectoryBrowserError(f"The server directory could not be listed: {exc}") from exc

    entries.sort(key=lambda item: item["name"].casefold())
    return {
        "current_path": str(current),
        "parent_path": parent_path,
        "root_view": False,
        "entries": entries,
        "truncated": truncated,
    }
