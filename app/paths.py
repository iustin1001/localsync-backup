"""Where LocalSync keeps its own files."""

from __future__ import annotations

import os
from pathlib import Path


APP_DIRECTORY = Path(__file__).resolve().parent
DATABASE_PATH = Path(
    os.environ.get(
        "LOCALSYNC_DATABASE_PATH", APP_DIRECTORY.parent / "data" / "localsync.db"
    )
)
DATA_DIRECTORY = DATABASE_PATH.parent
LOG_PATH = DATA_DIRECTORY / "localsync-service.log"
CRASH_LOG_PATH = DATA_DIRECTORY / "localsync-crash.log"
