"""Complete runs of saved groups: outcomes, retries, safety stops, recovery, alerts."""

from __future__ import annotations

from datetime import datetime
import os
from pathlib import Path
import shutil
import sqlite3
import threading
import time

import pytest

from app import file_ops, group_service, notifications
from app.database import Database, DatabaseError, SCHEMA_VERSION
from app.errors import SafetyStop, SyncCancelled, SyncError
from app.group_service import cancel_group_run, prune_versions, run_saved_group
from app.health import group_health, is_overdue
from app.instance_lock import AlreadyRunning, InstanceLock
from app.monitoring import MonitoringService
from app.progress import ProgressTracker
from conftest import held_open, windows_only
from test_executor import FakeSnapshots
from test_groups import group_payload


@pytest.fixture
def database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "data" / "localsync.db")
    database.initialize()
    database.update_settings({"lock_wait_seconds": 0})
    return database


@pytest.fixture
def messages(database: Database, monkeypatch) -> list[str]:
    """Collect Telegram messages instead of sending them."""

    database.update_telegram_settings(
        {"enabled": True, "bot_token": "1:token", "chat_id": "42", "notify_sync_success": False}
    )
    sent: list[str] = []
    monkeypatch.setattr(
        notifications, "_deliver_in_background", lambda _telegram, text: sent.append(text)
    )
    return sent


def calendar_group(database: Database, source: Path, destination: Path, **overrides) -> dict:
    values = {
        "monitoring_enabled": True,
        "monitor_schedule_type": "calendar",
        "monitor_weekdays": list(range(7)),
        "monitor_time": datetime.fromtimestamp(time.time() + 6 * 3600).strftime("%H:%M"),
        "delete_extras": True,
        "monitor_confirm_deletions": True,
        "exclusions": [],
        **overrides,
    }
    return database.create_group(group_payload(source, [destination], **values))


def automatic_run(database: Database, group: dict, **options):
    provider = options.pop("provider", None) or FakeSnapshots(Path("/"), Path("/"), "not available")
    return run_saved_group(
        database,
        group["id"],
        trigger_type="monitor",
        confirm_deletions=True,
        attempt=database.get_group(group["id"])["retry_count"] + 1,
        provider=provider,
        **options,
    )


# --------------------------------------------------------------------------- retries and alerts


@windows_only
def test_failed_backup_is_retried_quietly_and_only_then_reported(
    database: Database, folders, messages: list[str]
) -> None:
    source, destination = folders
    for name in ("a.txt", "b.txt"):
        (source / name).write_text("new", encoding="utf-8")
        (destination / name).write_text("old!", encoding="utf-8")
    database.update_settings({"retry_attempts": 2, "retry_delay_minutes": 10})
    group = calendar_group(database, source, destination)

    with held_open(destination / "b.txt", share="read"):
        result = automatic_run(database, group)
        assert result.status == "partial"
        assert result.summary["copies"] == 1 and result.summary["failures"] == 1
        state = database.get_group(group["id"])
        assert 590 < state["retry_at"] - time.time() < 610
        assert group_health(state, time.time()) == "retrying"
        assert messages == []

        # The first retry waits twice as long as the original delay.
        assert database.claim_due_run(group["id"], state["retry_at"] + 1) == "retry"
        assert automatic_run(database, group).status == "failed"
        state = database.get_group(group["id"])
        assert 1190 < state["retry_at"] - time.time() < 1210
        assert messages == []

        assert database.claim_due_run(group["id"], state["retry_at"] + 1) == "retry"
        automatic_run(database, group)
        state = database.get_group(group["id"])
        assert state["retry_at"] is None
        assert group_health(state, time.time()) == "failing"

    assert len(messages) == 1
    assert "FAILED" in messages[0] and "b.txt" in messages[0]
    assert "Attempts: 3" in messages[0] and "Next run:" in messages[0]
    assert "is open in" in messages[0]

    result = automatic_run(database, group)
    assert result.status == "success"
    assert len(messages) == 2 and "RECOVERED" in messages[1]
    state = database.get_group(group["id"])
    assert state["consecutive_failures"] == 0 and state["retry_count"] == 0
    assert group_health(state, time.time()) == "ok"


def test_persistent_failure_is_reported_once_and_then_once_a_day(
    database: Database, folders, messages: list[str]
) -> None:
    source, destination = folders
    database.update_settings({"retry_attempts": 0})
    group = calendar_group(database, source, destination)
    shutil.rmtree(source)
    for _ in range(3):
        with pytest.raises(SyncError, match="does not exist"):
            automatic_run(database, group)
    assert len(messages) == 1

    state = database.get_alert_state(group["id"])
    database.set_alert_state(
        group["id"], state["alert_level"], state["alert_signature"], time.time() - 25 * 3600
    )
    with pytest.raises(SyncError):
        automatic_run(database, group)
    assert len(messages) == 2 and "STILL FAILING" in messages[1]


def test_frequent_checks_slow_down_while_they_fail(database: Database, folders) -> None:
    source, destination = folders
    group = database.create_group(
        group_payload(source, [destination], monitoring_enabled=True, monitor_interval_seconds=10)
    )
    shutil.rmtree(source)
    pauses = []
    for _ in range(7):
        with pytest.raises(SyncError):
            automatic_run(database, group)
        pauses.append(round(database.get_group(group["id"])["next_run_at"] - time.time()))
    assert pauses[:3] == [20, 40, 80]
    assert pauses[-1] == 300
    # The same problem is stored once, however often it repeats.
    assert database.recent_runs(group["id"])["total"] == 1
    assert database.get_group(group["id"])["consecutive_failures"] == 7


def test_a_safety_stop_slows_down_frequent_checks_and_is_reported_at_once(
    database: Database, folders, messages: list[str]
) -> None:
    source, destination = folders
    (destination / "only-copy.txt").write_text("precious", encoding="utf-8")
    group = database.create_group(
        group_payload(
            source, [destination], monitoring_enabled=True, monitor_interval_seconds=10,
            delete_extras=True, monitor_confirm_deletions=True,
        )
    )
    for _ in range(3):
        with pytest.raises(SafetyStop):
            automatic_run(database, group)
    assert database.get_group(group["id"])["next_run_at"] - time.time() > 70
    assert len(messages) == 1
    assert database.recent_runs(group["id"])["total"] == 1


def test_permanent_conflicts_do_not_flood_the_history(database: Database, folders) -> None:
    side_a, side_b = folders
    for side, content in ((side_a, "one"), (side_b, "two")):
        (side / "a.txt").write_text(content, encoding="utf-8")
        os.utime(side / "a.txt", (1_700_000_000, 1_700_000_000))
    group = database.create_group(
        group_payload(side_a, [side_b], mode="two_way", monitoring_enabled=True)
    )
    for _ in range(3):
        assert automatic_run(database, group).status == "warning"
    assert database.recent_runs(group["id"])["total"] == 1


def test_a_folder_without_permission_is_reported_without_pointless_retries(
    database: Database, folders, messages: list[str], monkeypatch
) -> None:
    source, destination = folders
    (source / "private").mkdir()
    (source / "a.txt").write_text("a", encoding="utf-8")
    group = calendar_group(database, source, destination)
    original = os.scandir

    def denied(path="."):
        if os.fspath(path) == str(source / "private"):
            raise PermissionError(13, "Access is denied", os.fspath(path))
        return original(path)

    monkeypatch.setattr("app.sync_engine.os.scandir", denied)
    result = automatic_run(database, group)
    assert result.status == "partial" and (destination / "a.txt").exists()
    assert database.get_group(group["id"])["retry_at"] is None
    assert len(messages) == 1 and "INCOMPLETE" in messages[0] and "private" in messages[0]


def test_alert_decisions() -> None:
    decide = notifications.decide_alert
    healthy = {"alert_level": "ok", "alert_signature": "", "alert_sent_at": None}
    failing = {"alert_level": "failed", "alert_signature": "a", "alert_sent_at": 1000.0}
    day = 86400
    assert decide(healthy, "ok", "", 2000, day) == "none"
    assert decide(healthy, "failed", "a", 2000, day) == "alert"
    assert decide(failing, "failed", "a", 2000, day) == "none"
    assert decide(failing, "failed", "b", 2000, day) == "none"
    assert decide(failing, "failed", "b", 1000 + 3601, day) == "alert"
    assert decide(failing, "failed", "a", 1000 + day, day) == "reminder"
    assert decide(failing, "failed", "a", 1000 + 10 * day, 0) == "none"
    assert decide(failing, "ok", "", 2000, day) == "recovered"
    assert decide({**failing, "alert_sent_at": None}, "ok", "", 2000, day) == "none"


def test_telegram_delivery_is_repeated_only_for_network_problems(monkeypatch) -> None:
    attempts: list[str] = []
    done = threading.Event()

    def send(_token, _chat, text):
        attempts.append(text)
        if len(attempts) < 3:
            raise notifications.TelegramNotificationError("offline", retryable=True)
        done.set()

    monkeypatch.setattr(notifications, "DELIVERY_DELAYS", (0, 0.01, 0.01, 0.01))
    monkeypatch.setattr(notifications, "send_telegram_message", send)
    notifications._deliver_in_background({"bot_token": "1:t", "chat_id": "1"}, "hello")
    assert done.wait(5)
    assert attempts == ["hello"] * 3


# --------------------------------------------------------------------------- safety stops


def test_an_empty_source_never_wipes_the_backup(
    database: Database, folders, messages: list[str]
) -> None:
    source, destination = folders
    (destination / "only-copy.txt").write_text("precious", encoding="utf-8")
    group = calendar_group(database, source, destination)
    with pytest.raises(SafetyStop, match="source folder is empty"):
        automatic_run(database, group)
    assert (destination / "only-copy.txt").exists()
    # A person has to decide, so this is reported at once and not retried.
    assert database.get_group(group["id"])["retry_at"] is None
    assert len(messages) == 1

    result = run_saved_group(
        database, group["id"], trigger_type="manual", confirm_deletions=True
    )
    assert result.status == "success"
    assert not (destination / "only-copy.txt").exists()


def test_an_unattended_mass_deletion_is_stopped(database: Database, folders) -> None:
    source, destination = folders
    for index in range(30):
        (destination / f"{index}.txt").write_text("x", encoding="utf-8")
        if index < 12:
            (source / f"{index}.txt").write_text("x", encoding="utf-8")
    group = calendar_group(database, source, destination)
    with pytest.raises(SafetyStop, match="delete 18 of 30"):
        automatic_run(database, group)
    assert len(list(destination.iterdir())) == 30
    database.update_settings({"mirror_delete_limit_percent": 100})
    assert automatic_run(database, group).summary["files_deleted"] == 18


# --------------------------------------------------------------------------- snapshots


def test_virtual_machine_groups_are_planned_and_copied_from_one_snapshot(
    database: Database, folders, tmp_path: Path
) -> None:
    source, destination = folders
    (source / "machine.vhdx").write_bytes(b"disk at one moment")
    (source / "machine.avhdx").write_bytes(b"checkpoint at the same moment")
    frozen = tmp_path / "frozen"
    shutil.copytree(source, frozen)
    # The running machine keeps writing after the snapshot was made.
    (source / "machine.avhdx").write_bytes(b"newer")
    (source / "created-later.avhdx").write_bytes(b"newer")
    provider = FakeSnapshots(source, frozen)
    group = calendar_group(database, source, destination)
    result = automatic_run(database, group, provider=provider)
    assert result.status == "success" and result.summary["snapshot"] is True
    assert sorted(path.name for path in destination.iterdir()) == ["machine.avhdx", "machine.vhdx"]
    assert (destination / "machine.avhdx").read_bytes() == b"checkpoint at the same moment"
    assert provider.created == 1 and provider.deleted == ["shadow-1"]
    assert database.open_shadow_copies() == []
    # The history shows the real location, not the internal snapshot path.
    assert result.completed[0]["source"].startswith(str(source))


def test_snapshot_modes(database: Database, folders, tmp_path: Path) -> None:
    source, destination = folders
    (source / "notes.txt").write_text("notes", encoding="utf-8")
    provider = FakeSnapshots(source, source)
    group = calendar_group(database, source, destination)
    automatic_run(database, group, provider=provider)
    assert provider.created == 0

    (source / "notes.txt").write_text("changed", encoding="utf-8")
    database.update_group(group["id"], {**group, "snapshot_mode": "always"})
    assert automatic_run(database, group, provider=provider).summary["snapshot"] is True
    assert provider.created == 1

    (source / "notes.txt").write_text("changed again", encoding="utf-8")
    unavailable = FakeSnapshots(source, source, "LocalSync is not running as administrator.")
    result = automatic_run(database, group, provider=unavailable)
    assert result.status == "warning"
    assert "not running as administrator" in result.message
    # Nothing to copy means nothing could have been inconsistent.
    assert automatic_run(database, group, provider=unavailable).status == "no_change"


def test_frequently_checked_groups_do_not_create_a_snapshot_every_time(
    database: Database, folders
) -> None:
    source, destination = folders
    provider = FakeSnapshots(source, source)
    group = database.create_group(
        group_payload(source, [destination], monitoring_enabled=True, monitor_interval_seconds=10)
    )
    for content in (b"one", b"two!", b"three"):
        (source / "disk.vhdx").write_bytes(content)
        assert automatic_run(database, group, provider=provider).status == "success"
    assert (destination / "disk.vhdx").read_bytes() == b"three"
    assert provider.created == 1


# --------------------------------------------------------------------------- stopping and recovery


def test_a_run_can_be_stopped(database: Database, folders, monkeypatch) -> None:
    source, destination = folders
    (source / "big.bin").write_bytes(b"x" * 1024)
    group = calendar_group(database, source, destination)
    database.record_outcome(group["id"], "failed", time.time())
    copying = threading.Event()

    def endless_copy(_source, target, *, progress=None, cancel=None):
        Path(target).write_bytes(b"partial")
        copying.set()
        while True:
            cancel.wait(0.01)

    monkeypatch.setattr(file_ops, "copy_file", endless_copy)
    outcome: list[BaseException] = []

    def run() -> None:
        try:
            automatic_run(database, group)
        except SyncCancelled as exc:
            outcome.append(exc)

    worker = threading.Thread(target=run)
    worker.start()
    assert copying.wait(5)
    assert cancel_group_run(group["id"])
    worker.join(5)
    assert len(outcome) == 1
    assert list(destination.iterdir()) == []
    [run_record] = database.recent_runs(group["id"])["items"]
    assert run_record["status"] == "cancelled"
    state = database.get_group(group["id"])
    assert state["retry_at"] is None
    # An earlier failure must not turn into "protected" because somebody stopped a run.
    assert state["last_status"] == "failed"
    assert group_health(state, time.time()) == "failing"
    assert not cancel_group_run(group["id"])


def test_a_run_cut_off_by_a_power_failure_is_repeated_after_the_restart(
    database: Database, folders
) -> None:
    source, destination = folders
    group = calendar_group(database, source, destination)
    database.start_run(group["id"], group["name"], "monitor")
    interrupted, retried = database.recover_after_restart(time.time(), attempts=3)
    assert interrupted == 1 and retried == [group["name"]]
    [run_record] = database.recent_runs(group["id"])["items"]
    assert run_record["status"] == "interrupted"
    assert database.get_group(group["id"])["retry_at"] - time.time() < 61
    # Restarting again must not add another retry on top.
    assert database.recover_after_restart(time.time(), attempts=3) == (0, [])


def test_a_restart_repeats_the_last_failed_automatic_backup_only(
    database: Database, folders
) -> None:
    source, destination = folders
    group = calendar_group(database, source, destination)
    run_id = database.start_run(group["id"], group["name"], "manual")
    database.finish_run(run_id, "failed")
    database.record_outcome(group["id"], "failed", time.time())
    assert database.recover_after_restart(time.time(), attempts=3) == (0, [])
    run_id = database.start_run(group["id"], group["name"], "monitor")
    database.finish_run(run_id, "failed")
    assert database.recover_after_restart(time.time(), attempts=3) == (0, [group["name"]])


def test_the_scheduler_runs_a_due_retry_and_shuts_down_cleanly(
    database: Database, folders
) -> None:
    source, destination = folders
    (source / "a.txt").write_text("a", encoding="utf-8")
    group = calendar_group(database, source, destination)
    with database.connect() as connection:
        connection.execute(
            "UPDATE sync_groups SET retry_at = ? WHERE id = ?", (time.time() - 1, group["id"])
        )
    database.record_shadow_copy(
        FakeSnapshots(source, source).create(str(source))
    )
    provider = FakeSnapshots(source, source)
    service = MonitoringService(database, poll_seconds=0.02, provider=provider)
    service.start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline and database.get_group(group["id"])["last_status"] is None:
            time.sleep(0.02)
        assert service.healthy
    finally:
        service.stop()
    assert not service.healthy
    assert (destination / "a.txt").exists()
    # Leftover snapshots are removed and the database is backed up automatically.
    assert provider.deleted == ["shadow-1"] and database.open_shadow_copies() == []
    assert list(database.backup_directory.glob("*-auto-*.db"))


def test_abandoned_copies_are_removed_before_the_next_run(database: Database, folders) -> None:
    source, destination = folders
    (source / "a.txt").write_text("a", encoding="utf-8")
    abandoned = file_ops.new_temporary(destination / "disk.vhdx")
    abandoned.write_bytes(b"x" * 100)
    file_ops.release_temporary(abandoned)
    group = calendar_group(database, source, destination)
    result = automatic_run(database, group)
    assert not abandoned.exists()
    assert result.status == "success"
    assert "Removed 1 unfinished copy" in result.message


# --------------------------------------------------------------------------- versions


def test_only_the_newest_versions_are_kept(database: Database, folders, monkeypatch) -> None:
    source, destination = folders
    group = calendar_group(database, source, destination, versions_to_keep=2)
    clock = [1_800_000_000.0]
    monkeypatch.setattr(group_service.time, "time", lambda: clock[0])
    for number in range(5):
        (source / "a.txt").write_text(f"version {number}", encoding="utf-8")
        assert automatic_run(database, group).status == "success"
        clock[0] += 60
    saved = destination / file_ops.VERSIONS_DIRECTORY
    contents = [(path / "a.txt").read_text(encoding="utf-8") for path in sorted(saved.iterdir())]
    assert contents == ["version 2", "version 3"]
    (saved / "my notes").mkdir()
    assert prune_versions(destination, 1) == 1
    assert (saved / "my notes").exists()


# --------------------------------------------------------------------------- health and database


def test_overdue_depends_on_the_schedule(database: Database, folders) -> None:
    source, destination = folders
    group = calendar_group(database, source, destination, monitor_weekdays=[0, 2, 4, 6])
    now = time.time()
    day = 86400
    group["monitor_started_at"] = now - 30 * day
    assert not is_overdue({**group, "last_success_at": now - 2.4 * day}, now)
    assert is_overdue({**group, "last_success_at": now - 2.6 * day}, now)
    weekly = {**group, "monitor_weekdays": [5]}
    assert not is_overdue({**weekly, "last_success_at": now - 7.4 * day}, now)
    assert is_overdue({**weekly, "last_success_at": None}, now)
    assert not is_overdue({**group, "monitoring_enabled": False, "last_success_at": None}, now)
    assert group_health({**group, "last_success_at": now, "last_status": "success"}, now) == "ok"
    assert group_health(group, now, active=True) == "running"


def test_overdue_groups_are_reported_once(database: Database, folders, messages) -> None:
    source, destination = folders
    group = calendar_group(database, source, destination)
    later = time.time() + 5 * 86400
    assert notifications.notify_overdue_groups(database, later) == [group["name"]]
    assert notifications.notify_overdue_groups(database, later + 60) == []
    assert len(messages) == 1 and "OVERDUE" in messages[0]


def test_missed_backups_can_be_caught_up(database: Database, folders) -> None:
    source, destination = folders
    group = calendar_group(database, source, destination, catch_up_missed=True)
    now = time.time()
    with database.connect() as connection:
        connection.execute(
            "UPDATE sync_groups SET next_run_at = ? WHERE id = ?", (now - 7200, group["id"])
        )
    assert database.claim_due_run(group["id"], now) == "schedule"
    assert database.get_group(group["id"])["next_run_at"] > now
    assert database.claim_due_run(group["id"], now) is None


def test_upgrading_an_old_database_keeps_a_copy_and_the_known_state(tmp_path: Path) -> None:
    path = tmp_path / "localsync.db"
    database = Database(path)
    database.initialize()
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    group = calendar_group(database, source, destination)
    good = database.start_run(group["id"], group["name"], "monitor")
    database.finish_run(good, "success", summary={"copies": 1})
    bad = database.start_run(group["id"], group["name"], "monitor")
    database.finish_run(bad, "failed", message="Access is denied")
    new_columns = (
        "snapshot_mode", "verify_copies", "versions_to_keep", "catch_up_missed", "retry_at",
        "retry_count", "last_status", "last_finished_at", "last_success_at",
        "consecutive_failures", "alert_level", "alert_signature", "alert_sent_at",
    )
    with sqlite3.connect(path) as connection:
        for column in new_columns:
            connection.execute(f"ALTER TABLE sync_groups DROP COLUMN {column}")
        connection.execute("ALTER TABLE sync_runs DROP COLUMN attempt")
        connection.execute("ALTER TABLE sync_runs DROP COLUMN failures_json")
        connection.execute("DROP TABLE shadow_copies")
        connection.execute("PRAGMA user_version = 0")
    connection.close()

    database.initialize()
    upgraded = database.get_group(group["id"])
    assert upgraded["snapshot_mode"] == "auto" and upgraded["versions_to_keep"] == 0
    assert upgraded["last_status"] == "failed" and upgraded["last_success_at"]
    assert database.get_alert_state(group["id"])["alert_level"] == "failed"
    [saved] = database.backup_directory.glob(f"localsync-before-v{SCHEMA_VERSION}-*.db")
    connection = sqlite3.connect(saved)
    assert connection.execute("SELECT COUNT(*) FROM sync_runs").fetchone()[0] == 2
    connection.close()
    database.initialize()
    assert len(list(database.backup_directory.iterdir())) == 1


def test_a_damaged_or_newer_database_is_refused_with_advice(tmp_path: Path) -> None:
    path = tmp_path / "localsync.db"
    path.write_bytes(b"this is not a database" * 100)
    with pytest.raises(DatabaseError, match="is damaged"):
        Database(path).initialize()
    path.unlink()
    Database(path).initialize()
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version = 99")
    connection.close()
    with pytest.raises(DatabaseError, match="newer LocalSync version"):
        Database(path).initialize()


def test_old_automatic_database_backups_are_pruned(database: Database) -> None:
    database.create_backup(label="before-v4")
    for index in range(4):
        path = database.create_backup(keep=2)
        path.rename(path.with_name(f"localsync-auto-2026010{index}-000000.db"))
    database.create_backup(keep=2)
    assert len(list(database.backup_directory.glob("*-auto-*.db"))) == 2
    assert len(list(database.backup_directory.glob("*-before-v4-*.db"))) == 1


def test_only_one_process_can_use_a_database(tmp_path: Path) -> None:
    first = InstanceLock(tmp_path / "localsync.lock")
    second = InstanceLock(tmp_path / "localsync.lock")
    first.acquire()
    with pytest.raises(AlreadyRunning):
        second.acquire(wait_seconds=0.1)
    first.release()
    second.acquire(wait_seconds=1)
    second.release()


def test_progress_uses_bytes_and_estimates_the_remaining_time(monkeypatch) -> None:
    tracker = ProgressTracker()
    clock = [100.0]
    monkeypatch.setattr("app.progress.time.monotonic", lambda: clock[0])
    tracker.start(1, 1, "monitor")
    tracker.plan_ready(1, 2, 1000)
    for done in (0, 100, 200, 300):
        tracker.bytes_copied(1, done, 1000)
        clock[0] += 1
    state = tracker.get(1)
    assert state["percent"] == 30.0
    assert state["bytes_per_second"] == 100
    assert state["seconds_left"] == 7
    tracker.operation_started(1, 2, 2, {"action": "copy", "relative_path": "b"})
    assert tracker.get(1)["percent"] == 30.0


def test_a_linked_source_uses_the_snapshot_of_the_real_drive(
    database: Database, folders, tmp_path: Path
) -> None:
    source, destination = folders
    (source / "a.txt").write_text("a", encoding="utf-8")
    link = tmp_path / "link"
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(source), str(link))
    else:
        link.symlink_to(source, target_is_directory=True)
    asked: list[str] = []

    class Provider(FakeSnapshots):
        def volume_for(self, path: str) -> str:
            asked.append(path)
            return super().volume_for(path)

    group = calendar_group(database, link, destination, snapshot_mode="always")
    assert automatic_run(database, group, provider=Provider(source, source)).status == "success"
    assert asked == [str(source.resolve())]


def test_missing_snapshot_support_is_mentioned_without_raising_an_alarm(
    database: Database, folders, messages: list[str]
) -> None:
    source, destination = folders
    (source / "disk.vhdx").write_bytes(b"disk")
    group = calendar_group(database, source, destination)
    provider = FakeSnapshots(source, source, "LocalSync is not running as administrator.")
    result = automatic_run(database, group, provider=provider)
    assert result.status == "success"
    assert "copied without a snapshot" in result.message
    assert messages == []
