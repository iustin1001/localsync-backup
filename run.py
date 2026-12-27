"""Convenience entry point for LocalSync."""

import faulthandler
import logging
import os

import uvicorn

from app import __version__
from app.logging_setup import configure_logging, uvicorn_log_config
from app.paths import CRASH_LOG_PATH, LOG_PATH


def main() -> None:
    configure_logging(LOG_PATH)
    # Python cannot log a crash inside a native library, but it can still write a trace.
    crash_log = CRASH_LOG_PATH.open("a", encoding="utf-8")
    faulthandler.enable(crash_log)

    host = os.environ.get("LOCALSYNC_HOST", "127.0.0.1")
    port = int(os.environ.get("LOCALSYNC_PORT", "8082"))
    logging.getLogger("localsync").info(
        "Starting LocalSync %s on http://%s:%s", __version__, host, port
    )
    # Reloading can briefly mix old and new modules during multi-file updates.
    # LocalSync is a persistent local service, so stable single-process mode is
    # the safe default. Restart it manually after changing application code.
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        reload=False,
        access_log=False,
        log_config=uvicorn_log_config(),
        # Open progress streams would otherwise delay a shutdown for up to a minute.
        timeout_graceful_shutdown=5,
    )


if __name__ == "__main__":
    main()
