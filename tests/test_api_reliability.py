"""API behaviour added for unattended operation and web security."""

from __future__ import annotations

from pathlib import Path
import re
import time

from fastapi.testclient import TestClient
import pytest

from app import __version__, main as main_module
from app.main import app
from app.security import FREE_ATTEMPTS, LoginThrottle
from conftest import held_open, windows_only


@pytest.fixture
def client(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(main_module.database, "path", tmp_path / "data" / "api.db")
    monkeypatch.setattr(main_module, "login_throttle", LoginThrottle())
    with TestClient(app) as test_client:
        created = test_client.post(
            "/api/auth/setup", json={"username": "admin", "password": "secure-password"}
        )
        assert created.status_code == 200
        yield test_client


def create_group(client: TestClient, source: Path, destination: Path, **overrides) -> dict:
    payload = {
        "name": "Backup",
        "paths_a": [str(source)],
        "paths_b": [str(destination)],
        **overrides,
    }
    response = client.post("/api/groups", json=payload)
    assert response.status_code == 201, response.text
    return response.json()


def wait_for_status(client: TestClient, group_id: int) -> dict:
    deadline = time.time() + 10
    while time.time() < deadline:
        group = client.get(f"/api/groups/{group_id}").json()
        if group["last_status"] and group["health"] != "running":
            return group
        time.sleep(0.02)
    raise AssertionError("The run did not finish")


def test_reliability_options_are_saved_and_validated(client: TestClient, folders) -> None:
    group = create_group(
        client,
        *folders,
        snapshot_mode="always",
        verify_copies=True,
        versions_to_keep=5,
        catch_up_missed=True,
    )
    saved = client.get(f"/api/groups/{group['id']}").json()
    assert saved["snapshot_mode"] == "always" and saved["verify_copies"] is True
    assert saved["versions_to_keep"] == 5 and saved["catch_up_missed"] is True
    assert saved["health"] == "new"
    for invalid in ({"snapshot_mode": "sometimes"}, {"versions_to_keep": -1}):
        response = client.put(f"/api/groups/{group['id']}", json={**saved, **invalid})
        assert response.status_code == 422


def test_run_now_works_in_the_background(client: TestClient, folders) -> None:
    source, destination = folders
    (source / "a.txt").write_text("a", encoding="utf-8")
    group = create_group(client, source, destination)
    assert client.post(f"/api/groups/{group['id']}/run").status_code == 202
    finished = wait_for_status(client, group["id"])
    assert finished["last_status"] == "success" and finished["health"] == "ok"
    assert finished["last_success_at"]
    assert (destination / "a.txt").exists()
    assert client.post(f"/api/groups/{group['id']}/cancel").status_code == 409
    assert client.post("/api/groups/999/run").status_code == 404


def test_run_now_needs_consent_for_mirror_deletions(client: TestClient, folders) -> None:
    source, destination = folders
    (destination / "extra.txt").write_text("x", encoding="utf-8")
    group = create_group(client, source, destination, delete_extras=True)
    response = client.post(f"/api/groups/{group['id']}/run")
    assert response.status_code == 400 and "Preview" in response.json()["detail"]


@windows_only
def test_a_partial_run_is_answered_with_its_failures(client: TestClient, folders) -> None:
    source, destination = folders
    client.put("/api/admin/settings", json={
        **client.get("/api/admin/settings").json(), "lock_wait_seconds": 0,
    })
    for name in ("a.txt", "b.txt"):
        (source / name).write_text("new", encoding="utf-8")
        (destination / name).write_text("old!", encoding="utf-8")
    group = create_group(client, source, destination)
    with held_open(destination / "a.txt", share="read"):
        response = client.post(f"/api/groups/{group['id']}/sync", json={})
    result = response.json()
    assert response.status_code == 200
    assert result["status"] == "partial"
    assert [item["relative_path"] for item in result["failures"]] == ["a.txt"]
    assert [item["relative_path"] for item in result["operations"]] == ["b.txt"]
    [run] = client.get(f"/api/groups/{group['id']}/runs").json()["items"]
    details = client.get(f"/api/groups/{group['id']}/runs/{run['id']}").json()
    assert details["status"] == "partial"
    assert details["failures"][0]["category"] == "locked"


def test_preview_warns_when_the_destination_is_too_small(
    client: TestClient, folders, monkeypatch
) -> None:
    source, destination = folders
    (source / "big.bin").write_bytes(b"x" * 5000)
    group = create_group(client, source, destination)
    monkeypatch.setattr(main_module.file_ops, "free_bytes", lambda _path: 1000)
    preview = client.post(f"/api/groups/{group['id']}/preview").json()
    assert preview["status"] == "preview"
    assert "1000 B free" in preview["warnings"][0]


def test_system_status_and_log(client: TestClient) -> None:
    status = client.get("/api/system").json()
    assert status["scheduler_healthy"] is True
    assert isinstance(status["elevated"], bool)
    assert status["snapshots_available"] is (status["snapshots_problem"] is None)
    assert status["database_bytes"] > 0
    assert isinstance(client.get("/api/admin/log?lines=10").json()["lines"], list)
    client.post("/api/auth/logout")
    assert client.get("/api/system").status_code == 401
    assert client.get("/api/admin/log").status_code == 401


def test_health_fails_when_the_scheduler_stopped(client: TestClient) -> None:
    assert client.get("/api/health").json()["status"] == "ok"
    app.state.monitoring_service.stop()
    response = client.get("/api/health")
    assert response.status_code == 503 and response.json()["status"] == "degraded"


def test_settings_missing_from_a_request_are_not_reset(client: TestClient) -> None:
    settings = client.get("/api/admin/settings").json()
    settings["retry_attempts"] = 7
    assert client.put("/api/admin/settings", json=settings).json()["retry_attempts"] == 7
    del settings["retry_attempts"]
    assert client.put("/api/admin/settings", json=settings).json()["retry_attempts"] == 7
    settings["mirror_delete_limit_percent"] = 0
    assert client.put("/api/admin/settings", json=settings).status_code == 422


def test_repeated_wrong_passwords_are_slowed_down(client: TestClient) -> None:
    client.post("/api/auth/logout")
    wrong = {"username": "admin", "password": "wrong-password"}
    for _ in range(FREE_ATTEMPTS):
        assert client.post("/api/auth/login", json=wrong).status_code == 401
    blocked = client.post(
        "/api/auth/login", json={"username": "admin", "password": "secure-password"}
    )
    assert blocked.status_code == 429
    assert 0 < int(blocked.headers["retry-after"]) <= 5


def test_login_pauses_grow_and_end() -> None:
    throttle = LoginThrottle()
    for _ in range(FREE_ATTEMPTS - 1):
        throttle.failed("client", now=0)
    assert throttle.seconds_to_wait("client", now=0) == 0
    pauses = []
    for _ in range(9):
        throttle.failed("client", now=0)
        pauses.append(throttle.seconds_to_wait("client", now=0))
    assert pauses[:3] == [5, 10, 20] and pauses[-1] == 300
    assert throttle.seconds_to_wait("client", now=301) == 0
    assert throttle.seconds_to_wait("someone else", now=0) == 0
    throttle.succeeded("client")
    assert throttle.seconds_to_wait("client", now=0) == 0


def test_other_websites_cannot_change_anything(client: TestClient) -> None:
    headers = {"Sec-Fetch-Site": "cross-site"}
    blocked = client.post("/api/auth/logout", headers=headers)
    assert blocked.status_code == 403
    assert client.get("/api/groups").status_code == 200
    assert client.post("/api/auth/logout", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 204


def test_pages_and_service_agree_on_the_version(client: TestClient) -> None:
    """A page shows an update notice when the running service has another version."""

    assert client.get("/api/config").json()["version"] == __version__
    for page in ("/", "/admin"):
        versions = set(re.findall(r"/static/[\w.]+\?v=([^\"]+)", client.get(page).text))
        assert versions == {__version__}


def test_pages_are_protected_by_browser_policies(client: TestClient) -> None:
    for path in ("/", "/admin", "/static/app.js"):
        response = client.get(path)
        assert response.status_code == 200
        assert "default-src 'self'" in response.headers["content-security-policy"]
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
