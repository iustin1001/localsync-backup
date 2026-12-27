from pathlib import Path

from fastapi.testclient import TestClient
import pytest

from app import __version__, main as main_module
from app.main import app


@pytest.fixture
def authenticated_client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(main_module.database, "path", tmp_path / "api.db")
    with TestClient(app) as client:
        setup = client.post(
            "/api/auth/setup",
            json={"username": "admin", "password": "secure-password"},
        )
        assert setup.status_code == 200
        yield client


def test_health_is_public(authenticated_client: TestClient) -> None:
    response = authenticated_client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_storage_dashboard_is_authenticated_and_returns_snapshot(
    authenticated_client: TestClient, monkeypatch
) -> None:
    expected = {
        "generated_at": 123.0,
        "devices": [],
        "summary": {"device_count": 0},
        "warnings": [],
    }
    calls = []

    def snapshot(groups, *, thresholds=None, force=False):
        calls.append((groups, thresholds, force))
        return expected

    monkeypatch.setattr(main_module.storage_dashboard, "snapshot", snapshot)

    response = authenticated_client.get("/api/storage?refresh=true")

    assert response.status_code == 200
    assert response.json() == expected
    assert calls[0][0] == []
    assert calls[0][1]["storage_temperature_warning_c"] == 55
    assert calls[0][2] is True


def test_first_run_setup_login_and_protected_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(main_module.database, "path", tmp_path / "auth.db")
    with TestClient(app) as client:
        assert client.get("/api/groups").status_code == 401
        assert client.get("/api/auth/status").json()["setup_required"] is True

        setup = client.post(
            "/api/auth/setup", json={"username": "owner", "password": "initial-password"}
        )
        assert setup.status_code == 200
        assert client.get("/api/groups").status_code == 200

        assert client.post("/api/auth/logout").status_code == 204
        assert client.get("/api/groups").status_code == 401
        assert client.post(
            "/api/auth/login", json={"username": "owner", "password": "wrong-password"}
        ).status_code == 401
        assert client.post(
            "/api/auth/login", json={"username": "owner", "password": "initial-password"}
        ).status_code == 200


def test_preview_and_sync(tmp_path: Path, authenticated_client: TestClient) -> None:
    directory_a = tmp_path / "a"
    directory_b = tmp_path / "b"
    directory_a.mkdir()
    directory_b.mkdir()
    (directory_a / "hello.txt").write_text("hello", encoding="utf-8")
    payload = {
        "directory_a": str(directory_a),
        "directory_b": str(directory_b),
        "mode": "a_to_b",
        "delete_extras": False,
        "exclusions": [],
    }

    preview = authenticated_client.post("/api/preview", json=payload)
    assert preview.status_code == 200
    assert preview.json()["summary"]["copies"] == 1
    assert not (directory_b / "hello.txt").exists()

    result = authenticated_client.post("/api/sync", json=payload)
    assert result.status_code == 200
    assert (directory_b / "hello.txt").read_text(encoding="utf-8") == "hello"


def test_sync_requires_explicit_deletion_confirmation(
    tmp_path: Path, authenticated_client: TestClient
) -> None:
    directory_a = tmp_path / "a"
    directory_b = tmp_path / "b"
    directory_a.mkdir()
    directory_b.mkdir()
    (directory_b / "extra.txt").write_text("extra", encoding="utf-8")
    payload = {
        "directory_a": str(directory_a),
        "directory_b": str(directory_b),
        "mode": "a_to_b",
        "delete_extras": True,
        "confirm_deletions": False,
    }

    response = authenticated_client.post("/api/sync", json=payload)

    assert response.status_code == 400
    assert (directory_b / "extra.txt").exists()


def test_named_group_logs_are_paginated_and_include_details(
    tmp_path: Path, authenticated_client: TestClient
) -> None:
    source = tmp_path / "source"
    destination_one = tmp_path / "destination-one"
    destination_two = tmp_path / "destination-two"
    source.mkdir()
    destination_one.mkdir()
    destination_two.mkdir()
    (source / "group.txt").write_text("group content", encoding="utf-8")
    payload = {
        "name": "API group",
        "paths_a": [str(source)],
        "paths_b": [str(destination_one), str(destination_two)],
        "mode": "a_to_b",
        "delete_extras": False,
        "conflict_policy": "newer",
        "exclusions": [],
        "monitoring_enabled": False,
        "monitor_interval_seconds": 10,
        "monitor_permanent": True,
        "monitor_duration_minutes": 60,
        "monitor_confirm_deletions": False,
    }

    created_response = authenticated_client.post("/api/groups", json=payload)
    assert created_response.status_code == 201
    group_id = created_response.json()["id"]

    preview_response = authenticated_client.post(f"/api/groups/{group_id}/preview")
    assert preview_response.json()["summary"]["copies"] == 2
    sync_response = authenticated_client.post(
        f"/api/groups/{group_id}/sync", json={"confirm_deletions": False}
    )
    assert sync_response.status_code == 200

    history = authenticated_client.get(
        f"/api/groups/{group_id}/runs?page=1&page_size=10"
    ).json()
    assert history["total"] == 1
    assert history["page_size"] == 10
    assert history["items"][0]["status"] == "success"
    run_id = history["items"][0]["id"]

    details = authenticated_client.get(
        f"/api/groups/{group_id}/runs/{run_id}"
    ).json()
    assert len(details["operations"]) == 2
    assert {operation["action"] for operation in details["operations"]} == {"copy"}
    assert all(operation["relative_path"] == "group.txt" for operation in details["operations"])
    progress = authenticated_client.get(f"/api/groups/{group_id}/progress").json()
    assert progress["active"] is False
    assert progress["status"] == "success"
    assert progress["current"] == 2
    assert progress["total"] == 2

    # A second already-synchronized run succeeds but does not add log noise.
    second_sync = authenticated_client.post(
        f"/api/groups/{group_id}/sync", json={"confirm_deletions": False}
    )
    assert second_sync.status_code == 200
    unchanged_history = authenticated_client.get(
        f"/api/groups/{group_id}/runs?page=1&page_size=10"
    ).json()
    assert unchanged_history["total"] == 1


def test_admin_settings_and_credentials(authenticated_client: TestClient) -> None:
    settings = authenticated_client.get("/api/admin/settings").json()
    settings["history_retention_days"] = 90
    settings["default_history_page_size"] = 40

    updated = authenticated_client.put("/api/admin/settings", json=settings)
    assert updated.status_code == 200
    assert updated.json()["history_retention_days"] == 90
    assert updated.json()["default_history_page_size"] == 40

    credentials = authenticated_client.put(
        "/api/admin/credentials",
        json={
            "current_password": "secure-password",
            "username": "new-admin",
            "new_password": "new-secure-password",
        },
    )
    assert credentials.status_code == 200
    assert authenticated_client.get("/api/groups").status_code == 401
    assert authenticated_client.post(
        "/api/auth/login",
        json={"username": "new-admin", "password": "new-secure-password"},
    ).status_code == 200


def test_storage_threshold_validation_and_telegram_configuration(
    authenticated_client: TestClient, monkeypatch
) -> None:
    settings = authenticated_client.get("/api/admin/settings").json()
    invalid = dict(settings)
    invalid["storage_temperature_warning_c"] = 70
    invalid["storage_temperature_critical_c"] = 65
    assert authenticated_client.put("/api/admin/settings", json=invalid).status_code == 422

    invalid_ssd = dict(settings)
    invalid_ssd["storage_temperature_ssd_warning_c"] = 70
    invalid_ssd["storage_temperature_ssd_critical_c"] = 65
    assert authenticated_client.put("/api/admin/settings", json=invalid_ssd).status_code == 422

    assert authenticated_client.get("/api/admin/telegram").json()["bot_token_configured"] is False
    incomplete = authenticated_client.put(
        "/api/admin/telegram",
        json={
            "enabled": True,
            "bot_token": None,
            "chat_id": "123456",
            "notify_storage_alerts": True,
            "notify_recovery": True,
            "clear_bot_token": False,
        },
    )
    assert incomplete.status_code == 400

    saved = authenticated_client.put(
        "/api/admin/telegram",
        json={
            "enabled": True,
            "bot_token": "123456:example_token-ABC",
            "chat_id": "123456",
            "notify_storage_alerts": True,
            "notify_recovery": True,
            "clear_bot_token": False,
        },
    )
    assert saved.status_code == 200
    assert saved.json()["bot_token_configured"] is True
    assert "bot_token" not in saved.json()

    deliveries = []
    monkeypatch.setattr(
        main_module,
        "send_telegram_message",
        lambda token, chat_id, text: deliveries.append((token, chat_id, text)),
    )
    tested = authenticated_client.post("/api/admin/telegram/test")
    assert tested.status_code == 200
    assert deliveries[0][0] == "123456:example_token-ABC"
    assert deliveries[0][1] == "123456"


def test_server_directory_browser_lists_only_directories(
    tmp_path: Path, authenticated_client: TestClient
) -> None:
    folder = tmp_path / "browsed"
    (folder / "alpha").mkdir(parents=True)
    (folder / "Beta").mkdir()
    (folder / "file.txt").write_text("not a directory", encoding="utf-8")

    response = authenticated_client.post(
        "/api/browse-directories", json={"path": str(folder)}
    )

    assert response.status_code == 200
    result = response.json()
    assert result["current_path"] == str(folder.resolve())
    assert result["parent_path"] == str(tmp_path.resolve())
    assert [entry["name"] for entry in result["entries"]] == ["alpha", "Beta"]
    assert all(Path(entry["path"]).is_dir() for entry in result["entries"])
    assert result["root_view"] is False
    assert result["truncated"] is False


def test_server_directory_browser_rejects_invalid_paths(
    tmp_path: Path, authenticated_client: TestClient
) -> None:
    response = authenticated_client.post(
        "/api/browse-directories", json={"path": str(tmp_path / "missing")}
    )

    assert response.status_code == 400
    assert "does not exist" in response.json()["detail"]


def test_sftp_profile_api_masks_credentials_and_tests_connection(
    authenticated_client: TestClient, monkeypatch
) -> None:
    import app.database as database_module

    monkeypatch.setattr(database_module, "protect_secret", lambda value: f"enc:{value}")
    monkeypatch.setattr(
        database_module, "unprotect_secret", lambda value: value.removeprefix("enc:")
    )
    monkeypatch.setattr(
        main_module,
        "probe_host_key",
        lambda host, port, timeout: {
            "fingerprint": "SHA256:trustedkey",
            "key_type": "ssh-ed25519",
        },
    )
    probe = authenticated_client.post(
        "/api/remote-endpoints/probe-host-key",
        json={"host": "backup.example.test", "port": 22, "timeout_seconds": 5},
    )
    assert probe.status_code == 200

    created = authenticated_client.post(
        "/api/remote-endpoints",
        json={
            "name": "API backup",
            "host": "backup.example.test",
            "port": 22,
            "username": "backup",
            "auth_type": "password",
            "password": "secret-password",
            "private_key_path": "",
            "private_key_passphrase": None,
            "host_key_fingerprint": "SHA256:trustedkey",
            "timeout_seconds": 15,
            "max_retries": 2,
            "bandwidth_limit_kbps": 0,
        },
    )
    assert created.status_code == 201
    endpoint = created.json()
    assert endpoint["password_configured"] is True
    assert "password" not in endpoint

    monkeypatch.setattr(
        main_module,
        "test_sftp_connection",
        lambda configured, remote_path: {
            "connected": configured["password"] == "secret-password",
            "path": remote_path,
            "server_version": "SSH-2.0-test",
        },
    )
    tested = authenticated_client.post(
        f"/api/remote-endpoints/{endpoint['id']}/test",
        json={"remote_path": "/archives"},
    )
    assert tested.status_code == 200
    assert tested.json()["connected"] is True


def test_group_accepts_calendar_monitoring_schedule(
    tmp_path: Path, authenticated_client: TestClient
) -> None:
    source = tmp_path / "calendar-source"
    destination = tmp_path / "calendar-destination"
    source.mkdir()
    destination.mkdir()
    payload = {
        "name": "Nightly weekdays",
        "paths_a": [str(source)],
        "paths_b": [str(destination)],
        "mode": "a_to_b",
        "delete_extras": False,
        "conflict_policy": "newer",
        "exclusions": [],
        "monitoring_enabled": True,
        "monitor_schedule_type": "calendar",
        "monitor_weekdays": [0, 2, 4],
        "monitor_time": "23:30",
        "monitor_interval_seconds": 10,
        "monitor_permanent": True,
        "monitor_duration_minutes": 60,
        "monitor_confirm_deletions": False,
    }

    response = authenticated_client.post("/api/groups", json=payload)

    assert response.status_code == 201
    group = response.json()
    assert group["monitor_schedule_type"] == "calendar"
    assert group["monitor_weekdays"] == [0, 2, 4]
    assert group["monitor_time"] == "23:30"
    assert group["next_run_at"] is not None


@pytest.mark.parametrize(
    ("weekdays", "time_text"),
    [([], "12:00"), ([7], "12:00"), ([0], "25:00")],
)
def test_group_rejects_invalid_calendar_schedule(
    tmp_path: Path,
    authenticated_client: TestClient,
    weekdays: list[int],
    time_text: str,
) -> None:
    source = tmp_path / f"invalid-source-{time_text.replace(':', '-')}"
    destination = tmp_path / f"invalid-destination-{time_text.replace(':', '-')}"
    source.mkdir(exist_ok=True)
    destination.mkdir(exist_ok=True)
    response = authenticated_client.post(
        "/api/groups",
        json={
            "name": f"Invalid calendar {weekdays} {time_text}",
            "paths_a": [str(source)],
            "paths_b": [str(destination)],
            "monitor_schedule_type": "calendar",
            "monitor_weekdays": weekdays,
            "monitor_time": time_text,
        },
    )

    assert response.status_code == 422
