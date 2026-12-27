from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
import time

from app.database import Database, next_calendar_run
from app.monitoring import MonitoringService
from app.progress import progress_tracker


def group_payload(source: Path, destinations: list[Path], **overrides):
    payload = {
        "name": "Documents",
        "paths_a": [str(source)],
        "paths_b": [str(destination) for destination in destinations],
        "mode": "a_to_b",
        "delete_extras": False,
        "conflict_policy": "newer",
        "exclusions": ["*.tmp"],
        "monitoring_enabled": False,
        "monitor_interval_seconds": 2,
        "monitor_permanent": True,
        "monitor_duration_minutes": 60,
        "monitor_confirm_deletions": False,
    }
    payload.update(overrides)
    return payload


def test_sqlite_persists_named_group_and_paths(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destinations = [tmp_path / "one", tmp_path / "two"]
    source.mkdir()
    for destination in destinations:
        destination.mkdir()
    database_path = tmp_path / "localsync.db"
    database = Database(database_path)
    database.initialize()

    created = database.create_group(group_payload(source, destinations))
    reopened = Database(database_path)
    reopened.initialize()
    loaded = reopened.get_group(created["id"])

    assert loaded is not None
    assert loaded["name"] == "Documents"
    assert loaded["paths_a"] == [str(source)]
    assert loaded["paths_b"] == [str(path) for path in destinations]
    assert loaded["exclusions"] == ["*.tmp"]


def test_existing_database_is_migrated_with_calendar_defaults(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy.db"
    now = time.time()
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            """
            CREATE TABLE sync_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                mode TEXT NOT NULL,
                delete_extras INTEGER NOT NULL DEFAULT 0,
                conflict_policy TEXT NOT NULL DEFAULT 'newer',
                exclusions_json TEXT NOT NULL DEFAULT '[]',
                monitoring_enabled INTEGER NOT NULL DEFAULT 0,
                monitor_interval_seconds INTEGER NOT NULL DEFAULT 10,
                monitor_permanent INTEGER NOT NULL DEFAULT 1,
                monitor_duration_minutes INTEGER NOT NULL DEFAULT 60,
                monitor_confirm_deletions INTEGER NOT NULL DEFAULT 0,
                monitor_started_at REAL,
                next_run_at REAL,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO sync_groups (name, mode, created_at, updated_at)
            VALUES ('Legacy group', 'a_to_b', ?, ?)
            """,
            (now, now),
        )

    database = Database(database_path)
    database.initialize()
    group = database.get_group(1)

    assert group is not None
    assert group["monitor_schedule_type"] == "interval"
    assert group["monitor_weekdays"] == [0, 1, 2, 3, 4, 5, 6]
    assert group["monitor_time"] == "02:00"


def test_temperature_threshold_migration_inherits_customized_legacy_values(
    tmp_path: Path,
) -> None:
    database = Database(tmp_path / "temperature-settings.db")
    database.initialize()
    database.update_settings(
        {
            "storage_temperature_warning_c": 43,
            "storage_temperature_critical_c": 57,
        }
    )
    with database.connect() as connection:
        connection.execute(
            "DELETE FROM app_settings WHERE key IN (?, ?, ?, ?)",
            (
                "storage_temperature_ssd_warning_c",
                "storage_temperature_ssd_critical_c",
                "storage_temperature_hdd_warning_c",
                "storage_temperature_hdd_critical_c",
            ),
        )

    database.initialize()
    settings = database.get_settings()

    assert settings["storage_temperature_ssd_warning_c"] == 43
    assert settings["storage_temperature_ssd_critical_c"] == 57
    assert settings["storage_temperature_hdd_warning_c"] == 43
    assert settings["storage_temperature_hdd_critical_c"] == 57


def test_deleting_group_also_deletes_its_history(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    database = Database(tmp_path / "delete.db")
    database.initialize()
    group = database.create_group(group_payload(source, [destination]))
    run_id = database.start_run(group["id"], group["name"], "manual")
    database.finish_run(run_id, "success", summary={"copies": 0})

    assert database.delete_group(group["id"])

    with database.connect() as connection:
        remaining = connection.execute(
            "SELECT COUNT(*) FROM sync_runs WHERE group_name = ?", (group["name"],)
        ).fetchone()[0]
    assert remaining == 0


def test_history_retention_and_pagination(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    database = Database(tmp_path / "history.db")
    database.initialize()
    group = database.create_group(group_payload(source, [destination]))
    for index in range(15):
        run_id = database.start_run(group["id"], group["name"], "manual")
        database.finish_run(
            run_id,
            "success",
            summary={"copies": index},
            operations=[{"action": "copy", "relative_path": f"file-{index}.txt"}],
        )
    old_run_id = database.start_run(group["id"], group["name"], "manual")
    database.finish_run(old_run_id, "success")
    with database.connect() as connection:
        connection.execute(
            "UPDATE sync_runs SET started_at = ? WHERE id = ?",
            (time.time() - 3 * 86400, old_run_id),
        )

    database.update_settings({"history_retention_days": 1})
    first_page = database.recent_runs(group["id"], page=1, page_size=10)
    second_page = database.recent_runs(group["id"], page=2, page_size=10)

    assert first_page["total"] == 15
    assert len(first_page["items"]) == 10
    assert len(second_page["items"]) == 5
    assert database.get_run(group["id"], old_run_id) is None

    legacy_list = database.recent_runs(group["id"], 10)
    assert isinstance(legacy_list, list)
    assert len(legacy_list) == 10


def test_monitoring_service_runs_due_group(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "automatic.txt").write_text("monitored", encoding="utf-8")
    database = Database(tmp_path / "monitor.db")
    database.initialize()
    group = database.create_group(
        group_payload(source, [destination], monitoring_enabled=True)
    )
    with database.connect() as connection:
        connection.execute(
            "UPDATE sync_groups SET next_run_at = ? WHERE id = ?",
            (time.time() - 1, group["id"]),
        )

    service = MonitoringService(database, poll_seconds=0.02, workers=1)
    service.start()
    deadline = time.time() + 3
    while time.time() < deadline and not (destination / "automatic.txt").exists():
        time.sleep(0.02)
    service.stop()

    assert (destination / "automatic.txt").read_text(encoding="utf-8") == "monitored"
    runs = database.recent_runs(group["id"])
    assert runs["items"][0]["trigger_type"] == "monitor"
    assert runs["items"][0]["status"] == "success"
    details = database.get_run(group["id"], runs["items"][0]["id"])
    assert details is not None
    assert details["operations"][0]["relative_path"] == "automatic.txt"


def test_no_change_run_is_not_kept_in_history(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    (source / "same.txt").write_text("same", encoding="utf-8")
    (destination / "same.txt").write_text("same", encoding="utf-8")
    database = Database(tmp_path / "no-change.db")
    database.initialize()
    group = database.create_group(group_payload(source, [destination]))

    from app.group_service import run_saved_group

    run_saved_group(
        database,
        group["id"],
        trigger_type="monitor",
        confirm_deletions=False,
    )

    history = database.recent_runs(group["id"])
    assert history["total"] == 0
    progress = progress_tracker.get(group["id"])
    assert progress["active"] is False
    assert progress["status"] == "no_change"


def test_calendar_schedule_persists_and_advances_to_selected_local_time(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    database = Database(tmp_path / "calendar.db")
    database.initialize()

    now = time.time()
    target_local = datetime.fromtimestamp(now).astimezone() + timedelta(hours=1)
    weekdays = [target_local.weekday()]
    time_text = target_local.strftime("%H:%M")
    group = database.create_group(
        group_payload(
            source,
            [destination],
            monitoring_enabled=True,
            monitor_schedule_type="calendar",
            monitor_weekdays=weekdays,
            monitor_time=time_text,
        )
    )

    assert group["monitor_schedule_type"] == "calendar"
    assert group["monitor_weekdays"] == weekdays
    assert group["monitor_time"] == time_text
    expected = next_calendar_run(weekdays, time_text, now)
    assert abs(group["next_run_at"] - expected) < 2

    with database.connect() as connection:
        connection.execute(
            "UPDATE sync_groups SET next_run_at = ? WHERE id = ?",
            (now - 1, group["id"]),
        )
    assert database.claim_and_advance_monitor(group["id"], now)
    advanced = database.get_group(group["id"])
    assert advanced is not None
    assert abs(advanced["next_run_at"] - expected) < 2


def test_stale_calendar_occurrence_is_skipped_instead_of_caught_up(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    destination.mkdir()
    database = Database(tmp_path / "stale-calendar.db")
    database.initialize()
    local_now = datetime.now().astimezone()
    group = database.create_group(
        group_payload(
            source,
            [destination],
            monitoring_enabled=True,
            monitor_schedule_type="calendar",
            monitor_weekdays=[local_now.weekday()],
            monitor_time=local_now.strftime("%H:%M"),
        )
    )
    now = time.time()
    with database.connect() as connection:
        connection.execute(
            "UPDATE sync_groups SET next_run_at = ? WHERE id = ?",
            (now - 301, group["id"]),
        )

    assert not database.claim_and_advance_monitor(group["id"], now)
    advanced = database.get_group(group["id"])
    assert advanced is not None
    assert advanced["next_run_at"] > now
