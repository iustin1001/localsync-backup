"""One rotating log file with timestamps for the server, the scheduler, and every run."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
from typing import Any


LOG_FILE_BYTES = 2 * 1024 * 1024
LOG_FILE_COUNT = 5


class _QuietRotatingFileHandler(RotatingFileHandler):
    """Keep logging when Windows refuses to rename a log that somebody has open."""

    def rotate(self, source: str, dest: str) -> None:
        try:
            super().rotate(source, dest)
        except OSError:
            pass


class LogStream:
    """Send stray output such as a crash report to the log instead of losing it."""

    encoding = "utf-8"
    errors = "replace"

    def __init__(self, level: int):
        self._level = level
        self._logger = logging.getLogger("localsync.output")

    def write(self, text: str) -> int:
        for line in text.splitlines():
            if line.strip():
                self._logger.log(self._level, "%s", line.rstrip())
        return len(text)

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


def configure_logging(log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S"
    )
    file_handler = _QuietRotatingFileHandler(
        log_path, maxBytes=LOG_FILE_BYTES, backupCount=LOG_FILE_COUNT, encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers[:] = [file_handler]
    # pythonw.exe has no console. Everywhere else the messages stay visible too.
    if sys.stderr is not None:
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(formatter)
        root.addHandler(console)
    else:
        # A failing log file would otherwise report its error to itself, over and over.
        logging.raiseExceptions = False
    if sys.stdout is None:
        sys.stdout = LogStream(logging.INFO)  # type: ignore[assignment]
    if sys.stderr is None:
        sys.stderr = LogStream(logging.ERROR)  # type: ignore[assignment]
    # Paramiko reports every connection step. Its errors reach the runs anyway.
    logging.getLogger("paramiko").setLevel(logging.WARNING)


def uvicorn_log_config() -> dict[str, Any]:
    """Let the web server use the handlers configured above."""

    return {
        "version": 1,
        "disable_existing_loggers": False,
        "loggers": {
            name: {"handlers": [], "level": "INFO", "propagate": True}
            for name in ("uvicorn", "uvicorn.error", "uvicorn.access")
        },
    }


def read_log_tail(log_path: Path, lines: int) -> list[str]:
    """Return the newest lines without loading a large file into memory."""

    try:
        with log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - lines * 400))
            text = handle.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return []
    return text.splitlines()[-lines:]
