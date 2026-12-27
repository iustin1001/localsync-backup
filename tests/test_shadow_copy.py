"""The Windows snapshot provider, without needing administrator rights."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from app import shadow_copy
from app.shadow_copy import ShadowCopyError, WindowsShadowProvider, is_live_file


def answer(stdout: str, stderr: str = "", returncode: int = 0):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


@pytest.fixture
def replies(monkeypatch) -> SimpleNamespace:
    """Queue PowerShell answers and record what was asked."""

    queue: list = []
    asked: list[dict] = []

    def run(script, *, timeout, variables=None):
        asked.append(variables or {})
        # User data must never become part of the script text.
        assert "C:" not in script and "shadow-id" not in script
        reply = queue.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(shadow_copy, "run_powershell", run)
    monkeypatch.setattr(shadow_copy.time, "sleep", lambda _seconds: None)
    return SimpleNamespace(queue=queue, asked=asked)


CREATED = '{"code":0,"id":"{ABC}","device":"\\\\\\\\?\\\\GLOBALROOT\\\\Device\\\\HarddiskVolumeShadowCopy7"}'


def test_create_returns_the_device(replies) -> None:
    replies.queue.append(answer(CREATED))
    shadow = WindowsShadowProvider().create("C:\\")
    assert shadow.id == "{ABC}"
    assert shadow.device == "\\\\?\\GLOBALROOT\\Device\\HarddiskVolumeShadowCopy7"
    assert replies.asked == [{"LOCALSYNC_SHADOW_VOLUME": "C:\\"}]


def test_create_waits_while_windows_is_busy(replies) -> None:
    replies.queue.extend([answer('{"code":9}'), answer('{"code":9}'), answer(CREATED)])
    assert WindowsShadowProvider().create("C:\\").id == "{ABC}"
    assert replies.queue == []


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (answer('{"code":6}'), "not enough free space"),
        (answer('{"code":42}'), "Windows error 42"),
        (answer(""), "no answer"),
        (answer("[]"), "unreadable"),
        (
            answer("", "Invoke-CimMethod : Access denied \nAt line:4 char:12\n+ $created = ..."),
            "^Access denied$",
        ),
        (subprocess.TimeoutExpired("powershell", 1), "in time"),
        (OSError("missing"), "could not be started"),
    ],
)
def test_create_explains_failures(replies, reply, message: str) -> None:
    replies.queue.append(reply)
    with pytest.raises(ShadowCopyError, match=message):
        WindowsShadowProvider().create("C:\\")


def test_delete_reports_failures(replies) -> None:
    replies.queue.extend([answer(""), answer("", "Remove-CimInstance : Not found At line:3 x", 1)])
    provider = WindowsShadowProvider()
    provider.delete("shadow-id")
    with pytest.raises(ShadowCopyError, match="could not be removed: Not found$"):
        provider.delete("shadow-id")


def test_snapshots_need_a_suitable_drive(monkeypatch) -> None:
    provider = WindowsShadowProvider()
    monkeypatch.setattr(shadow_copy, "is_elevated", lambda: False)
    assert provider.unavailable_reason("C:\\Data")
    monkeypatch.setattr(shadow_copy, "is_elevated", lambda: True)
    if shadow_copy.os.name == "nt":
        assert "network" in provider.unavailable_reason("\\\\server\\share\\folder")
        assert provider.unavailable_reason("C:\\Windows") is None


def test_live_files_are_recognised_by_their_type() -> None:
    assert is_live_file("Virtual Machines/ABC.VMRS")
    assert is_live_file("disk.avhdx")
    assert not is_live_file("photo.jpg")
