"""Run fixed PowerShell snippets without a console window."""

from __future__ import annotations

import ctypes
import os
import subprocess


def powershell_path() -> str:
    """Use the copy that ships with Windows, never whatever comes first in PATH."""

    system_root = os.environ.get("SystemRoot", r"C:\Windows")
    return os.path.join(system_root, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")


def run_powershell(
    script: str,
    *,
    timeout: float,
    variables: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a script. Values are passed as environment variables, never pasted into code."""

    environment = dict(os.environ)
    environment.update(variables or {})
    return subprocess.run(
        [
            powershell_path(),
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            "[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)\n" + script,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        env=environment,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def is_elevated() -> bool:
    """Return whether this process may use administrator-only features."""

    if os.name != "nt":
        return hasattr(os, "geteuid") and os.geteuid() == 0
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False
