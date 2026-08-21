"""Convenience entry point for LocalSync."""

from datetime import datetime
from pathlib import Path
import sys
import uvicorn


def prepare_background_output() -> None:
    """Give pythonw.exe streams that Uvicorn can use for logging."""

    if sys.stdout is not None and sys.stderr is not None:
        return

    data_directory = Path(__file__).resolve().parent / "data"
    data_directory.mkdir(parents=True, exist_ok=True)
    log_path = data_directory / "localsync-service.log"
    previous_log_path = data_directory / "localsync-service.log.1"
    if log_path.exists() and log_path.stat().st_size >= 2 * 1024 * 1024:
        previous_log_path.unlink(missing_ok=True)
        log_path.replace(previous_log_path)

    background_output = log_path.open("a", encoding="utf-8", buffering=1)
    if sys.stdout is None:
        sys.stdout = background_output
    if sys.stderr is None:
        sys.stderr = background_output
    print(f"\n[{datetime.now().astimezone().isoformat(timespec='seconds')}] Starting LocalSync")


if __name__ == "__main__":
    prepare_background_output()
    # Reloading can briefly mix old and new modules during multi-file updates.
    # LocalSync is a persistent local service, so stable single-process mode is
    # the safe default. Restart it manually after changing application code.
    uvicorn.run(
        "app.main:app",
        host="127.0.0.1",
        port=8082,
        reload=False,
        access_log=False,
    )
