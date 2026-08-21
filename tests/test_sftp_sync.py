from pathlib import Path
import stat
from types import SimpleNamespace

import app.database as database_module
import app.sftp_sync as sftp_module
from app.database import Database, DatabaseError
from app.secret_store import _protect_portable, _unprotect_portable
from app.sftp_sync import (
    SFTPExecutionPool,
    make_sftp_uri,
    parse_sftp_uri,
    plan_sftp_one_way,
    plan_sftp_to_many,
)


def endpoint_payload(**overrides):
    payload = {
        "name": "Backup server",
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
        "clear_password": False,
        "clear_private_key_passphrase": False,
    }
    payload.update(overrides)
    return payload


def test_linux_style_secret_store_encrypts_with_an_installation_key(
    tmp_path: Path, monkeypatch
) -> None:
    key_path = tmp_path / "credentials.key"
    monkeypatch.setenv("LOCALSYNC_SECRET_KEY_PATH", str(key_path))

    protected = _protect_portable(b"remote-password")

    assert protected.startswith("fernet:")
    assert "remote-password" not in protected
    assert _unprotect_portable(protected) == "remote-password"
    assert key_path.exists()


def test_remote_endpoint_secrets_are_masked_and_references_prevent_deletion(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(database_module, "protect_secret", lambda value: f"encrypted:{value}")
    monkeypatch.setattr(
        database_module,
        "unprotect_secret",
        lambda value: value.removeprefix("encrypted:"),
    )
    database = Database(tmp_path / "sftp.db")
    database.initialize()

    endpoint = database.create_remote_endpoint(endpoint_payload())
    assert endpoint["password_configured"] is True
    assert "password" not in endpoint
    revealed = database.get_remote_endpoint(endpoint["id"], include_secrets=True)
    assert revealed["password"] == "secret-password"

    source = tmp_path / "source"
    source.mkdir()
    group = database.create_group(
        {
            "name": "Remote backup",
            "paths_a": [str(source)],
            "paths_b": [make_sftp_uri(endpoint["id"], "/archives")],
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
    )
    assert group["paths_b"] == [f"sftp://{endpoint['id']}/archives"]
    try:
        database.delete_remote_endpoint(endpoint["id"])
    except DatabaseError as exc:
        assert "still used" in str(exc)
    else:
        raise AssertionError("A referenced endpoint must not be deleted")


def test_sftp_uri_and_remote_planner(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "folder").mkdir()
    (source / "folder" / "new.txt").write_text("remote backup", encoding="utf-8")

    class FakeSftp:
        def listdir_attr(self, path):
            assert path == "/backup"
            return [
                SimpleNamespace(
                    filename="old.txt",
                    st_mode=stat.S_IFREG | 0o644,
                    st_size=3,
                    st_mtime=1,
                )
            ]

        def close(self):
            pass

    class FakeClient:
        def close(self):
            pass

    monkeypatch.setattr(
        sftp_module, "connect_sftp", lambda _endpoint: (FakeClient(), FakeSftp())
    )
    endpoint = {"id": 7, **endpoint_payload()}
    plan = plan_sftp_one_way(
        source,
        endpoint,
        "/backup",
        target_id=3,
        delete_extras=True,
    )

    assert parse_sftp_uri("sftp://7/backup") == (7, "/backup")
    assert {operation.transport for operation in plan.operations} == {"sftp"}
    actions = {(operation.action, operation.relative_path) for operation in plan.operations}
    assert ("mkdir", "folder") in actions
    assert ("copy", "folder/new.txt") in actions
    assert ("delete_file", "old.txt") in actions
    assert plan.remote_contexts[3]["endpoint"]["host"] == "backup.example.test"


def test_sftp_source_can_download_atomically_to_multiple_local_paths(
    tmp_path: Path, monkeypatch
) -> None:
    destinations = [tmp_path / "restore-one", tmp_path / "restore-two"]
    for destination in destinations:
        destination.mkdir()
    remote_file = SimpleNamespace(
        filename="document.txt",
        st_mode=stat.S_IFREG | 0o644,
        st_size=7,
        st_mtime=100,
        st_atime=100,
    )

    class FakeSftp:
        def stat(self, path):
            if path == "/restore":
                return SimpleNamespace(st_mode=stat.S_IFDIR | 0o755)
            if path == "/restore/document.txt":
                return remote_file
            raise FileNotFoundError(path)

        def listdir_attr(self, path):
            assert path == "/restore"
            return [remote_file]

        def get(self, remote_path, local_path, callback):
            assert remote_path == "/restore/document.txt"
            Path(local_path).write_bytes(b"content")
            callback(7, 7)

        def close(self):
            pass

    class FakeClient:
        def close(self):
            pass

    monkeypatch.setattr(
        sftp_module, "connect_sftp", lambda _endpoint: (FakeClient(), FakeSftp())
    )
    endpoint = {"id": 9, **endpoint_payload()}
    plan = plan_sftp_to_many(
        endpoint,
        "/restore",
        destinations,
        target_id=1,
    )
    downloads = [operation for operation in plan.operations if operation.action == "copy"]
    assert len(downloads) == 2
    assert all(operation.source == "sftp://9/restore/document.txt" for operation in downloads)

    pool = SFTPExecutionPool(plan.remote_contexts)
    try:
        completed, warnings = pool.execute(downloads[0])
    finally:
        pool.close()
    assert completed is True
    assert warnings == []
    assert (destinations[0] / "document.txt").read_bytes() == b"content"
