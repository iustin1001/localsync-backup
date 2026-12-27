"""The service log must survive a missing console, rotation, and open log viewers."""

from __future__ import annotations

import logging
import sys
from pathlib import Path

import pytest

from app import logging_setup
from app.logging_setup import configure_logging, read_log_tail


@pytest.fixture(autouse=True)
def restore_logging(monkeypatch):
    root = logging.getLogger()
    handlers, level, raising = list(root.handlers), root.level, logging.raiseExceptions
    monkeypatch.setattr(sys, "stdout", sys.stdout)
    monkeypatch.setattr(sys, "stderr", sys.stderr)
    yield
    for handler in root.handlers:
        if handler not in handlers:
            handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.raiseExceptions = raising


def test_output_without_a_console_ends_up_in_the_log(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    path = tmp_path / "data" / "service.log"
    configure_logging(path)
    print("a stray line")
    sys.stderr.write("Traceback\n  details\n")
    logging.getLogger("localsync.runs").info("Größe geändert")
    lines = path.read_text(encoding="utf-8").splitlines()
    assert "INFO    localsync.output: a stray line" in lines[0]
    assert "ERROR   localsync.output: Traceback" in lines[1]
    assert "Größe geändert" in lines[3]
    assert not sys.stderr.isatty()


def test_the_log_rotates_and_continues_while_a_viewer_has_it_open(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(logging_setup, "LOG_FILE_BYTES", 2000)
    monkeypatch.setattr(sys, "stderr", None)
    path = tmp_path / "service.log"
    configure_logging(path)
    log = logging.getLogger("localsync.test")
    for number in range(100):
        log.info("message %s", number)
    assert (tmp_path / "service.log.1").exists()
    with path.open("rb"):
        for number in range(100, 200):
            log.info("message %s", number)
    log.info("the end")
    assert read_log_tail(path, 1)[0].endswith("the end")


def test_reading_the_end_of_a_log(tmp_path: Path) -> None:
    assert read_log_tail(tmp_path / "missing.log", 10) == []
    path = tmp_path / "service.log"
    path.write_text("".join(f"line {number}\n" for number in range(5000)), encoding="utf-8")
    assert read_log_tail(path, 3) == ["line 4997", "line 4998", "line 4999"]
