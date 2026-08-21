"""Native operating-system directory selection for the local web UI."""

from __future__ import annotations

from pathlib import Path
import threading


class DirectoryPickerError(Exception):
    """Raised when the native directory chooser cannot be displayed."""


_picker_lock = threading.Lock()


def select_directory(initial_path: str | None = None) -> str | None:
    """Show the native folder chooser and return an absolute selected path."""

    with _picker_lock:
        try:
            import tkinter as tk
            from tkinter import filedialog

            root = tk.Tk()
            root.withdraw()
            root.attributes("-topmost", True)
            root.update()
            options: dict[str, object] = {
                "parent": root,
                "title": "Select a folder for LocalSync",
                "mustexist": True,
            }
            if initial_path:
                candidate = Path(initial_path).expanduser()
                if candidate.is_dir():
                    options["initialdir"] = str(candidate.resolve())
            try:
                selected = filedialog.askdirectory(**options)
            finally:
                root.destroy()
        except Exception as exc:
            raise DirectoryPickerError(
                "The native folder chooser could not be opened. You can still type or paste the path."
            ) from exc

    if not selected:
        return None
    return str(Path(selected).resolve())
