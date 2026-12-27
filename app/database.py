"""SQLite persistence for synchronization groups and run history."""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
import hmac
import json
import logging
from datetime import datetime, time as clock_time, timedelta
from pathlib import Path
import secrets
import sqlite3
import time
from typing import Any, Iterator

from .secret_store import SecretStoreError, protect_secret, unprotect_secret
from .shadow_copy import ShadowCopy


logger = logging.getLogger("localsync.database")

SCHEMA_VERSION = 4
BACKUP_DIRECTORY = "backups"
COMPLETED_STATUSES = {"success", "warning", "no_change"}
FAILED_STATUSES = {"failed", "partial", "interrupted"}
# Repeated checks slow down to this pace while a frequently checked group is failing.
MAX_FAILING_INTERVAL_SECONDS = 300
# Lists never need the stored details, which can be megabytes per run.
RUN_LIST_COLUMNS = (
    "id, group_id, group_name, trigger_type, status, started_at, finished_at, "
    "summary_json, message, attempt"
)


class DatabaseError(Exception):
    """A user-facing database error."""


def next_calendar_run(weekdays: list[int], time_text: str, after_timestamp: float) -> float:
    """Return the next selected local weekday/time strictly after a timestamp."""

    if not weekdays:
        raise DatabaseError("Select at least one weekday for calendar monitoring.")
    try:
        hour, minute = (int(part) for part in time_text.split(":"))
        selected_time = clock_time(hour=hour, minute=minute)
    except (TypeError, ValueError) as exc:
        raise DatabaseError("Scheduled time must use the HH:MM format.") from exc

    after_local = datetime.fromtimestamp(after_timestamp).astimezone()
    selected_days = set(weekdays)
    for day_offset in range(8):
        candidate_date = after_local.date() + timedelta(days=day_offset)
        if candidate_date.weekday() not in selected_days:
            continue
        # astimezone() on a naive value applies the computer's local timezone,
        # including the operating system's daylight-saving rules.
        candidate = datetime.combine(candidate_date, selected_time).astimezone()
        if candidate.timestamp() > after_timestamp:
            return candidate.timestamp()
    raise DatabaseError("Could not calculate the next scheduled synchronization.")


class Database:
    def __init__(self, path: Path):
        self.path = path

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a connection, commit on success, roll back on error, and always close it."""

        connection = sqlite3.connect(self.path, timeout=30)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            with connection:
                yield connection
        finally:
            connection.close()

    @property
    def backup_directory(self) -> Path:
        return self.path.parent / BACKUP_DIRECTORY

    def _prepare_existing_file(self) -> int:
        """Check an existing database and save a copy before changing its structure."""

        if not self.path.exists() or self.path.stat().st_size == 0:
            return SCHEMA_VERSION
        try:
            with self.connect() as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                result = connection.execute("PRAGMA quick_check(1)").fetchone()[0]
        except sqlite3.DatabaseError as exc:
            result = str(exc)
            version = 0
        if result != "ok":
            raise DatabaseError(
                f"The database {self.path} is damaged ({result}). Stop LocalSync, move the file "
                f"away, and copy the newest file from {self.backup_directory} to its place."
            )
        if version > SCHEMA_VERSION:
            raise DatabaseError(
                "This database was created by a newer LocalSync version. Install that version, "
                f"or restore a copy from {self.backup_directory}."
            )
        if version < SCHEMA_VERSION:
            saved = self.create_backup(label=f"before-v{SCHEMA_VERSION}")
            logger.info("Saved a copy of the database before upgrading it: %s", saved)
        return version

    def create_backup(self, *, label: str = "", keep: int | None = None) -> Path:
        """Write a consistent copy of the database and prune old automatic copies."""

        self.backup_directory.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        prefix = f"{self.path.stem}-{label}-" if label else f"{self.path.stem}-auto-"
        target = self.backup_directory / f"{prefix}{stamp}.db"
        unfinished = target.with_suffix(".partial")
        unfinished.unlink(missing_ok=True)
        try:
            with self.connect() as connection:
                copy = sqlite3.connect(unfinished)
                try:
                    connection.backup(copy)
                    if copy.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                        raise DatabaseError("The new database backup is not readable.")
                finally:
                    copy.close()
            unfinished.replace(target)
        finally:
            unfinished.unlink(missing_ok=True)
        if keep is not None and not label:
            for old in sorted(self.backup_directory.glob(f"{prefix}*.db"), reverse=True)[max(1, keep):]:
                old.unlink(missing_ok=True)
        return target

    def latest_backup_at(self) -> float | None:
        times = [
            path.stat().st_mtime for path in self.backup_directory.glob(f"{self.path.stem}-*.db")
        ]
        return max(times, default=None)

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        previous_version = self._prepare_existing_file()
        with self.connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS sync_groups (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    mode TEXT NOT NULL CHECK (mode IN ('a_to_b', 'b_to_a', 'two_way')),
                    delete_extras INTEGER NOT NULL DEFAULT 0,
                    conflict_policy TEXT NOT NULL DEFAULT 'newer'
                        CHECK (conflict_policy IN ('newer', 'a_wins', 'b_wins')),
                    exclusions_json TEXT NOT NULL DEFAULT '[]',
                    monitoring_enabled INTEGER NOT NULL DEFAULT 0,
                    monitor_schedule_type TEXT NOT NULL DEFAULT 'interval',
                    monitor_weekdays_json TEXT NOT NULL DEFAULT '[0,1,2,3,4,5,6]',
                    monitor_time TEXT NOT NULL DEFAULT '02:00',
                    monitor_interval_seconds INTEGER NOT NULL DEFAULT 10,
                    monitor_permanent INTEGER NOT NULL DEFAULT 1,
                    monitor_duration_minutes INTEGER NOT NULL DEFAULT 60,
                    monitor_confirm_deletions INTEGER NOT NULL DEFAULT 0,
                    monitor_started_at REAL,
                    next_run_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_paths (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL REFERENCES sync_groups(id) ON DELETE CASCADE,
                    side TEXT NOT NULL CHECK (side IN ('A', 'B')),
                    path TEXT NOT NULL,
                    position INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(group_id, path)
                );

                CREATE TABLE IF NOT EXISTS sync_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER REFERENCES sync_groups(id) ON DELETE SET NULL,
                    group_name TEXT NOT NULL,
                    trigger_type TEXT NOT NULL CHECK (trigger_type IN ('manual', 'monitor')),
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    summary_json TEXT,
                    message TEXT,
                    operations_json TEXT,
                    conflicts_json TEXT,
                    warnings_json TEXT,
                    details_omitted INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS admin_users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    password_hash TEXT NOT NULL,
                    password_salt TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL REFERENCES admin_users(id) ON DELETE CASCADE,
                    token_hash TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS app_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS telegram_settings (
                    singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
                    enabled INTEGER NOT NULL DEFAULT 0,
                    bot_token TEXT NOT NULL DEFAULT '',
                    chat_id TEXT NOT NULL DEFAULT '',
                    notify_storage_alerts INTEGER NOT NULL DEFAULT 1,
                    notify_recovery INTEGER NOT NULL DEFAULT 1,
                    notify_sync_failures INTEGER NOT NULL DEFAULT 1,
                    notify_sync_warnings INTEGER NOT NULL DEFAULT 1,
                    notify_sync_success INTEGER NOT NULL DEFAULT 0,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS remote_endpoints (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                    protocol TEXT NOT NULL DEFAULT 'sftp' CHECK (protocol = 'sftp'),
                    host TEXT NOT NULL,
                    port INTEGER NOT NULL DEFAULT 22,
                    username TEXT NOT NULL,
                    auth_type TEXT NOT NULL DEFAULT 'password'
                        CHECK (auth_type IN ('password', 'private_key', 'agent')),
                    password_secret TEXT NOT NULL DEFAULT '',
                    private_key_path TEXT NOT NULL DEFAULT '',
                    private_key_passphrase_secret TEXT NOT NULL DEFAULT '',
                    host_key_fingerprint TEXT NOT NULL DEFAULT '',
                    timeout_seconds INTEGER NOT NULL DEFAULT 15,
                    max_retries INTEGER NOT NULL DEFAULT 2,
                    bandwidth_limit_kbps INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS shadow_copies (
                    id TEXT PRIMARY KEY,
                    volume TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_sync_groups_due
                    ON sync_groups(monitoring_enabled, next_run_at);
                CREATE INDEX IF NOT EXISTS idx_sync_runs_group
                    ON sync_runs(group_id, started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_token
                    ON auth_sessions(token_hash, expires_at);
                """
            )
            for column, definition in {
                "snapshot_mode": "TEXT NOT NULL DEFAULT 'auto'",
                "verify_copies": "INTEGER NOT NULL DEFAULT 0",
                "versions_to_keep": "INTEGER NOT NULL DEFAULT 0",
                "catch_up_missed": "INTEGER NOT NULL DEFAULT 0",
                "retry_at": "REAL",
                "retry_count": "INTEGER NOT NULL DEFAULT 0",
                "last_status": "TEXT",
                "last_finished_at": "REAL",
                "last_success_at": "REAL",
                "consecutive_failures": "INTEGER NOT NULL DEFAULT 0",
                "alert_level": "TEXT NOT NULL DEFAULT 'ok'",
                "alert_signature": "TEXT NOT NULL DEFAULT ''",
                "alert_sent_at": "REAL",
            }.items():
                self._ensure_column(connection, "sync_groups", column, definition)
            self._ensure_column(connection, "sync_runs", "failures_json", "TEXT")
            self._ensure_column(connection, "sync_runs", "attempt", "INTEGER NOT NULL DEFAULT 1")
            self._ensure_column(connection, "sync_runs", "operations_json", "TEXT")
            self._ensure_column(connection, "sync_runs", "conflicts_json", "TEXT")
            self._ensure_column(connection, "sync_runs", "warnings_json", "TEXT")
            self._ensure_column(
                connection, "sync_runs", "details_omitted", "INTEGER NOT NULL DEFAULT 0"
            )
            self._ensure_column(
                connection,
                "sync_groups",
                "monitor_schedule_type",
                "TEXT NOT NULL DEFAULT 'interval'",
            )
            self._ensure_column(
                connection,
                "sync_groups",
                "monitor_weekdays_json",
                "TEXT NOT NULL DEFAULT '[0,1,2,3,4,5,6]'",
            )
            self._ensure_column(
                connection,
                "sync_groups",
                "monitor_time",
                "TEXT NOT NULL DEFAULT '02:00'",
            )
            self._ensure_column(
                connection,
                "telegram_settings",
                "notify_sync_failures",
                "INTEGER NOT NULL DEFAULT 1",
            )
            self._ensure_column(
                connection,
                "telegram_settings",
                "notify_sync_warnings",
                "INTEGER NOT NULL DEFAULT 1",
            )
            self._ensure_column(
                connection,
                "telegram_settings",
                "notify_sync_success",
                "INTEGER NOT NULL DEFAULT 0",
            )
            defaults = {
                "history_retention_days": "30",
                "session_duration_hours": "24",
                "default_history_page_size": "10",
                "default_monitor_interval_seconds": "10",
                "max_logged_operations": "20000",
                "preview_timeout_seconds": "120",
                "storage_temperature_warning_c": "55",
                "storage_temperature_critical_c": "65",
                "storage_wear_warning_percent": "80",
                "storage_wear_critical_percent": "95",
                "storage_used_warning_percent": "90",
                "storage_used_critical_percent": "97",
                "storage_error_warning_count": "1",
                "storage_alert_check_interval_seconds": "60",
                "retry_attempts": "3",
                "retry_delay_minutes": "10",
                "lock_wait_seconds": "60",
                "mirror_delete_limit_percent": "50",
                "alert_repeat_hours": "24",
                "database_backups_to_keep": "7",
            }
            connection.executemany(
                "INSERT OR IGNORE INTO app_settings (key, value) VALUES (?, ?)",
                defaults.items(),
            )
            # Preserve an installation's existing temperature policy when the
            # per-media-type settings are introduced.  Fresh databases inherit
            # the defaults above; upgraded databases inherit any values the
            # administrator already chose for the former global setting.
            connection.executemany(
                """
                INSERT OR IGNORE INTO app_settings (key, value)
                SELECT ?, value FROM app_settings WHERE key = ?
                """,
                [
                    ("storage_temperature_ssd_warning_c", "storage_temperature_warning_c"),
                    ("storage_temperature_ssd_critical_c", "storage_temperature_critical_c"),
                    ("storage_temperature_hdd_warning_c", "storage_temperature_warning_c"),
                    ("storage_temperature_hdd_critical_c", "storage_temperature_critical_c"),
                ],
            )
            connection.execute(
                """
                INSERT OR IGNORE INTO telegram_settings
                    (singleton_id, enabled, bot_token, chat_id,
                     notify_storage_alerts, notify_recovery, notify_sync_failures,
                     notify_sync_warnings, notify_sync_success, updated_at)
                VALUES (1, 0, '', '', 1, 1, 1, 1, 0, ?)
                """,
                (time.time(),),
            )
            if previous_version < 4:
                self._derive_group_state(connection)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        self.cleanup_old_runs()
        self.cleanup_expired_sessions()

    @staticmethod
    def _ensure_column(
        connection: sqlite3.Connection, table: str, column: str, definition: str
    ) -> None:
        existing = {
            row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in existing:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    @staticmethod
    def _derive_group_state(connection: sqlite3.Connection) -> None:
        """Fill the new per-group status from the run history of an older version."""

        connection.execute(
            """
            UPDATE sync_groups SET
                last_status = (
                    SELECT status FROM sync_runs WHERE group_id = sync_groups.id
                    ORDER BY started_at DESC LIMIT 1
                ),
                last_finished_at = (
                    SELECT finished_at FROM sync_runs WHERE group_id = sync_groups.id
                    ORDER BY started_at DESC LIMIT 1
                ),
                last_success_at = (
                    SELECT MAX(finished_at) FROM sync_runs
                    WHERE group_id = sync_groups.id AND status IN ('success', 'warning')
                )
            """
        )
        # Older versions reported every failure at once, so a recovery is worth reporting too.
        connection.execute(
            """
            UPDATE sync_groups SET alert_level = 'failed', consecutive_failures = 1,
                alert_sent_at = last_finished_at
            WHERE last_status = 'failed'
            """
        )

    @staticmethod
    def _hash_password(password: str, salt: bytes) -> str:
        return hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=2**14,
            r=8,
            p=1,
            dklen=32,
        ).hex()

    def setup_required(self) -> bool:
        with self.connect() as connection:
            row = connection.execute("SELECT COUNT(*) AS count FROM admin_users").fetchone()
            return row["count"] == 0

    def create_initial_admin(self, username: str, password: str) -> dict[str, Any]:
        now = time.time()
        salt = secrets.token_bytes(16)
        password_hash = self._hash_password(password, salt)
        try:
            with self.connect() as connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0]
                if existing:
                    raise DatabaseError("Initial administrator setup has already been completed.")
                cursor = connection.execute(
                    """
                    INSERT INTO admin_users
                        (username, password_hash, password_salt, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (username, password_hash, salt.hex(), now, now),
                )
                return {"id": int(cursor.lastrowid), "username": username}
        except sqlite3.IntegrityError as exc:
            raise DatabaseError("This administrator username is already in use.") from exc

    def authenticate_admin(self, username: str, password: str) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM admin_users WHERE username = ? COLLATE NOCASE", (username,)
            ).fetchone()
        if row is None:
            # Perform equivalent work to reduce username timing differences.
            self._hash_password(password, b"\0" * 16)
            return None
        candidate = self._hash_password(password, bytes.fromhex(row["password_salt"]))
        if not hmac.compare_digest(candidate, row["password_hash"]):
            return None
        return {"id": row["id"], "username": row["username"]}

    def create_session(self, user_id: int, duration_hours: int) -> str:
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = time.time()
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO auth_sessions (user_id, token_hash, created_at, expires_at)
                VALUES (?, ?, ?, ?)
                """,
                (user_id, token_hash, now, now + duration_hours * 3600),
            )
        return raw_token

    def get_session_user(self, raw_token: str | None) -> dict[str, Any] | None:
        if not raw_token:
            return None
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT admin_users.id, admin_users.username, auth_sessions.expires_at
                FROM auth_sessions
                JOIN admin_users ON admin_users.id = auth_sessions.user_id
                WHERE auth_sessions.token_hash = ? AND auth_sessions.expires_at > ?
                """,
                (token_hash, time.time()),
            ).fetchone()
        if row is None:
            return None
        return {"id": row["id"], "username": row["username"], "expires_at": row["expires_at"]}

    def delete_session(self, raw_token: str | None) -> None:
        if not raw_token:
            return
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        with self.connect() as connection:
            connection.execute("DELETE FROM auth_sessions WHERE token_hash = ?", (token_hash,))

    def cleanup_expired_sessions(self) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                "DELETE FROM auth_sessions WHERE expires_at <= ?", (time.time(),)
            )
            return cursor.rowcount

    def update_admin_credentials(
        self,
        user_id: int,
        current_password: str,
        username: str,
        new_password: str | None,
    ) -> None:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM admin_users WHERE id = ?", (user_id,)).fetchone()
            if row is None:
                raise DatabaseError("Administrator account was not found.")
            candidate = self._hash_password(
                current_password, bytes.fromhex(row["password_salt"])
            )
            if not hmac.compare_digest(candidate, row["password_hash"]):
                raise DatabaseError("Current password is incorrect.")
            salt = secrets.token_bytes(16) if new_password else bytes.fromhex(row["password_salt"])
            password_hash = (
                self._hash_password(new_password, salt) if new_password else row["password_hash"]
            )
            try:
                connection.execute(
                    """
                    UPDATE admin_users
                    SET username = ?, password_hash = ?, password_salt = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (username, password_hash, salt.hex(), time.time(), user_id),
                )
                connection.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
            except sqlite3.IntegrityError as exc:
                raise DatabaseError("This administrator username is already in use.") from exc

    def get_settings(self) -> dict[str, int]:
        with self.connect() as connection:
            rows = connection.execute("SELECT key, value FROM app_settings").fetchall()
        return {row["key"]: int(row["value"]) for row in rows}

    def update_settings(self, settings: dict[str, int]) -> dict[str, int]:
        with self.connect() as connection:
            connection.executemany(
                """
                INSERT INTO app_settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                [(key, str(value)) for key, value in settings.items()],
            )
        self.cleanup_old_runs()
        self.cleanup_expired_sessions()
        return self.get_settings()

    def get_telegram_settings(self, *, include_token: bool = False) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM telegram_settings WHERE singleton_id = 1"
            ).fetchone()
        if row is None:
            raise DatabaseError("Telegram settings have not been initialized.")
        result: dict[str, Any] = {
            "enabled": bool(row["enabled"]),
            "chat_id": row["chat_id"],
            "notify_storage_alerts": bool(row["notify_storage_alerts"]),
            "notify_recovery": bool(row["notify_recovery"]),
            "notify_sync_failures": bool(row["notify_sync_failures"]),
            "notify_sync_warnings": bool(row["notify_sync_warnings"]),
            "notify_sync_success": bool(row["notify_sync_success"]),
            "bot_token_configured": bool(row["bot_token"]),
        }
        if include_token:
            result["bot_token"] = row["bot_token"]
        return result

    def update_telegram_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT bot_token FROM telegram_settings WHERE singleton_id = 1"
            ).fetchone()
            if row is None:
                raise DatabaseError("Telegram settings have not been initialized.")
            bot_token = row["bot_token"]
            if settings.get("clear_bot_token"):
                bot_token = ""
            elif settings.get("bot_token") is not None:
                bot_token = str(settings["bot_token"]).strip()
            connection.execute(
                """
                UPDATE telegram_settings
                SET enabled = ?, bot_token = ?, chat_id = ?,
                    notify_storage_alerts = ?, notify_recovery = ?,
                    notify_sync_failures = ?, notify_sync_warnings = ?,
                    notify_sync_success = ?, updated_at = ?
                WHERE singleton_id = 1
                """,
                (
                    int(bool(settings.get("enabled"))),
                    bot_token,
                    str(settings.get("chat_id") or "").strip(),
                    int(bool(settings.get("notify_storage_alerts", True))),
                    int(bool(settings.get("notify_recovery", True))),
                    int(bool(settings.get("notify_sync_failures", True))),
                    int(bool(settings.get("notify_sync_warnings", True))),
                    int(bool(settings.get("notify_sync_success", False))),
                    time.time(),
                ),
            )
        return self.get_telegram_settings()

    @staticmethod
    def _decode_remote_endpoint(
        row: sqlite3.Row, *, include_secrets: bool = False
    ) -> dict[str, Any]:
        endpoint: dict[str, Any] = {
            "id": int(row["id"]),
            "name": row["name"],
            "protocol": row["protocol"],
            "host": row["host"],
            "port": int(row["port"]),
            "username": row["username"],
            "auth_type": row["auth_type"],
            "private_key_path": row["private_key_path"],
            "host_key_fingerprint": row["host_key_fingerprint"],
            "timeout_seconds": int(row["timeout_seconds"]),
            "max_retries": int(row["max_retries"]),
            "bandwidth_limit_kbps": int(row["bandwidth_limit_kbps"]),
            "password_configured": bool(row["password_secret"]),
            "private_key_passphrase_configured": bool(row["private_key_passphrase_secret"]),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_secrets:
            try:
                endpoint["password"] = unprotect_secret(row["password_secret"])
                endpoint["private_key_passphrase"] = unprotect_secret(
                    row["private_key_passphrase_secret"]
                )
            except SecretStoreError as exc:
                raise DatabaseError(str(exc)) from exc
        return endpoint

    def list_remote_endpoints(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM remote_endpoints ORDER BY name COLLATE NOCASE"
            ).fetchall()
        return [self._decode_remote_endpoint(row) for row in rows]

    def get_remote_endpoint(
        self, endpoint_id: int, *, include_secrets: bool = False
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM remote_endpoints WHERE id = ?", (endpoint_id,)
            ).fetchone()
        return self._decode_remote_endpoint(row, include_secrets=include_secrets) if row else None

    def create_remote_endpoint(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        try:
            password_secret = protect_secret(str(payload.get("password") or ""))
            passphrase_secret = protect_secret(
                str(payload.get("private_key_passphrase") or "")
            )
        except SecretStoreError as exc:
            raise DatabaseError(str(exc)) from exc
        try:
            with self.connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO remote_endpoints (
                        name, protocol, host, port, username, auth_type,
                        password_secret, private_key_path, private_key_passphrase_secret,
                        host_key_fingerprint, timeout_seconds, max_retries,
                        bandwidth_limit_kbps, created_at, updated_at
                    ) VALUES (?, 'sftp', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload["name"], payload["host"], payload["port"],
                        payload["username"], payload["auth_type"], password_secret,
                        payload.get("private_key_path") or "", passphrase_secret,
                        payload.get("host_key_fingerprint") or "",
                        payload["timeout_seconds"], payload["max_retries"],
                        payload["bandwidth_limit_kbps"], now, now,
                    ),
                )
                endpoint_id = int(cursor.lastrowid)
        except sqlite3.IntegrityError as exc:
            raise DatabaseError("A remote endpoint with this name already exists.") from exc
        endpoint = self.get_remote_endpoint(endpoint_id)
        assert endpoint is not None
        return endpoint

    def update_remote_endpoint(
        self, endpoint_id: int, payload: dict[str, Any]
    ) -> dict[str, Any] | None:
        with self.connect() as connection:
            existing = connection.execute(
                "SELECT * FROM remote_endpoints WHERE id = ?", (endpoint_id,)
            ).fetchone()
            if existing is None:
                return None
            try:
                password_secret = existing["password_secret"]
                if payload.get("clear_password"):
                    password_secret = ""
                elif payload.get("password") is not None:
                    password_secret = protect_secret(str(payload["password"]))
                passphrase_secret = existing["private_key_passphrase_secret"]
                if payload.get("clear_private_key_passphrase"):
                    passphrase_secret = ""
                elif payload.get("private_key_passphrase") is not None:
                    passphrase_secret = protect_secret(
                        str(payload["private_key_passphrase"])
                    )
                connection.execute(
                    """
                    UPDATE remote_endpoints SET
                        name = ?, host = ?, port = ?, username = ?, auth_type = ?,
                        password_secret = ?, private_key_path = ?,
                        private_key_passphrase_secret = ?, host_key_fingerprint = ?,
                        timeout_seconds = ?, max_retries = ?, bandwidth_limit_kbps = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        payload["name"], payload["host"], payload["port"],
                        payload["username"], payload["auth_type"], password_secret,
                        payload.get("private_key_path") or "", passphrase_secret,
                        payload.get("host_key_fingerprint") or "",
                        payload["timeout_seconds"], payload["max_retries"],
                        payload["bandwidth_limit_kbps"], time.time(), endpoint_id,
                    ),
                )
            except SecretStoreError as exc:
                raise DatabaseError(str(exc)) from exc
            except sqlite3.IntegrityError as exc:
                raise DatabaseError("A remote endpoint with this name already exists.") from exc
        return self.get_remote_endpoint(endpoint_id)

    def delete_remote_endpoint(self, endpoint_id: int) -> bool:
        uri_prefix = f"sftp://{endpoint_id}/%"
        with self.connect() as connection:
            used = connection.execute(
                "SELECT 1 FROM sync_paths WHERE path LIKE ? LIMIT 1", (uri_prefix,)
            ).fetchone()
            if used:
                raise DatabaseError(
                    "This SFTP endpoint is still used by a synchronization group."
                )
            cursor = connection.execute(
                "DELETE FROM remote_endpoints WHERE id = ?", (endpoint_id,)
            )
            return cursor.rowcount > 0

    def cleanup_old_runs(self) -> int:
        settings = self.get_settings()
        cutoff = time.time() - settings["history_retention_days"] * 86400
        with self.connect() as connection:
            cursor = connection.execute("DELETE FROM sync_runs WHERE started_at < ?", (cutoff,))
            return cursor.rowcount

    @staticmethod
    def _monitor_times(payload: dict[str, Any], now: float) -> tuple[float | None, float | None]:
        if not payload["monitoring_enabled"]:
            return None, None
        if payload.get("monitor_schedule_type", "interval") == "calendar":
            next_run = next_calendar_run(
                payload.get("monitor_weekdays", list(range(7))),
                payload.get("monitor_time", "02:00"),
                now,
            )
        else:
            next_run = now + payload["monitor_interval_seconds"]
        if not payload["monitor_permanent"]:
            next_run = min(next_run, now + payload["monitor_duration_minutes"] * 60)
        return now, next_run

    def create_group(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        monitor_started_at, next_run_at = self._monitor_times(payload, now)
        try:
            with self.connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO sync_groups (
                        name, mode, delete_extras, conflict_policy, exclusions_json,
                        monitoring_enabled, monitor_schedule_type, monitor_weekdays_json,
                        monitor_time, monitor_interval_seconds, monitor_permanent,
                        monitor_duration_minutes, monitor_confirm_deletions,
                        snapshot_mode, verify_copies, versions_to_keep, catch_up_missed,
                        monitor_started_at, next_run_at, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        payload["name"],
                        payload["mode"],
                        int(payload["delete_extras"]),
                        payload["conflict_policy"],
                        json.dumps(payload["exclusions"]),
                        int(payload["monitoring_enabled"]),
                        payload.get("monitor_schedule_type", "interval"),
                        json.dumps(payload.get("monitor_weekdays", list(range(7)))),
                        payload.get("monitor_time", "02:00"),
                        payload["monitor_interval_seconds"],
                        int(payload["monitor_permanent"]),
                        payload["monitor_duration_minutes"],
                        int(payload["monitor_confirm_deletions"]),
                        *self._reliability_values(payload),
                        monitor_started_at,
                        next_run_at,
                        now,
                        now,
                    ),
                )
                group_id = int(cursor.lastrowid)
                self._replace_paths(connection, group_id, payload["paths_a"], payload["paths_b"])
        except sqlite3.IntegrityError as exc:
            raise DatabaseError("A group with this name or path combination already exists.") from exc
        group = self.get_group(group_id)
        assert group is not None
        return group

    def update_group(self, group_id: int, payload: dict[str, Any]) -> dict[str, Any] | None:
        now = time.time()
        monitor_started_at, next_run_at = self._monitor_times(payload, now)
        try:
            with self.connect() as connection:
                cursor = connection.execute(
                    """
                    UPDATE sync_groups SET
                        name = ?, mode = ?, delete_extras = ?, conflict_policy = ?,
                        exclusions_json = ?, monitoring_enabled = ?,
                        monitor_schedule_type = ?, monitor_weekdays_json = ?, monitor_time = ?,
                        monitor_interval_seconds = ?, monitor_permanent = ?,
                        monitor_duration_minutes = ?, monitor_confirm_deletions = ?,
                        snapshot_mode = ?, verify_copies = ?, versions_to_keep = ?,
                        catch_up_missed = ?, monitor_started_at = ?, next_run_at = ?,
                        retry_at = NULL, retry_count = 0, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        payload["name"],
                        payload["mode"],
                        int(payload["delete_extras"]),
                        payload["conflict_policy"],
                        json.dumps(payload["exclusions"]),
                        int(payload["monitoring_enabled"]),
                        payload.get("monitor_schedule_type", "interval"),
                        json.dumps(payload.get("monitor_weekdays", list(range(7)))),
                        payload.get("monitor_time", "02:00"),
                        payload["monitor_interval_seconds"],
                        int(payload["monitor_permanent"]),
                        payload["monitor_duration_minutes"],
                        int(payload["monitor_confirm_deletions"]),
                        *self._reliability_values(payload),
                        monitor_started_at,
                        next_run_at,
                        now,
                        group_id,
                    ),
                )
                if cursor.rowcount == 0:
                    return None
                self._replace_paths(connection, group_id, payload["paths_a"], payload["paths_b"])
        except sqlite3.IntegrityError as exc:
            raise DatabaseError("A group with this name or path combination already exists.") from exc
        return self.get_group(group_id)

    @staticmethod
    def _reliability_values(payload: dict[str, Any]) -> tuple[str, int, int, int]:
        return (
            payload.get("snapshot_mode", "auto"),
            int(payload.get("verify_copies", False)),
            int(payload.get("versions_to_keep", 0)),
            int(payload.get("catch_up_missed", False)),
        )

    @staticmethod
    def _replace_paths(
        connection: sqlite3.Connection,
        group_id: int,
        paths_a: list[str],
        paths_b: list[str],
    ) -> None:
        connection.execute("DELETE FROM sync_paths WHERE group_id = ?", (group_id,))
        rows = [
            (group_id, "A", path, index) for index, path in enumerate(paths_a)
        ] + [
            (group_id, "B", path, index) for index, path in enumerate(paths_b)
        ]
        connection.executemany(
            "INSERT INTO sync_paths (group_id, side, path, position) VALUES (?, ?, ?, ?)",
            rows,
        )

    def get_group(self, group_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute("SELECT * FROM sync_groups WHERE id = ?", (group_id,)).fetchone()
            if row is None:
                return None
            return self._decode_group(connection, row)

    def list_groups(self) -> list[dict[str, Any]]:
        with self.connect() as connection:
            rows = connection.execute("SELECT * FROM sync_groups ORDER BY name COLLATE NOCASE").fetchall()
            return [self._decode_group(connection, row, include_last_run=True) for row in rows]

    def _decode_group(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        include_last_run: bool = False,
    ) -> dict[str, Any]:
        paths = connection.execute(
            "SELECT side, path FROM sync_paths WHERE group_id = ? ORDER BY side, position",
            (row["id"],),
        ).fetchall()
        group: dict[str, Any] = {
            "id": row["id"],
            "name": row["name"],
            "mode": row["mode"],
            "delete_extras": bool(row["delete_extras"]),
            "conflict_policy": row["conflict_policy"],
            "exclusions": json.loads(row["exclusions_json"]),
            "paths_a": [item["path"] for item in paths if item["side"] == "A"],
            "paths_b": [item["path"] for item in paths if item["side"] == "B"],
            "monitoring_enabled": bool(row["monitoring_enabled"]),
            "monitor_schedule_type": row["monitor_schedule_type"],
            "monitor_weekdays": json.loads(row["monitor_weekdays_json"]),
            "monitor_time": row["monitor_time"],
            "monitor_interval_seconds": row["monitor_interval_seconds"],
            "monitor_permanent": bool(row["monitor_permanent"]),
            "monitor_duration_minutes": row["monitor_duration_minutes"],
            "monitor_confirm_deletions": bool(row["monitor_confirm_deletions"]),
            "snapshot_mode": row["snapshot_mode"],
            "verify_copies": bool(row["verify_copies"]),
            "versions_to_keep": row["versions_to_keep"],
            "catch_up_missed": bool(row["catch_up_missed"]),
            "retry_at": row["retry_at"],
            "retry_count": row["retry_count"],
            "last_status": row["last_status"],
            "last_finished_at": row["last_finished_at"],
            "last_success_at": row["last_success_at"],
            "consecutive_failures": row["consecutive_failures"],
            "monitor_started_at": row["monitor_started_at"],
            "next_run_at": row["next_run_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if include_last_run:
            last_run = connection.execute(
                f"SELECT {RUN_LIST_COLUMNS} FROM sync_runs WHERE group_id = ? "
                "ORDER BY started_at DESC LIMIT 1",
                (row["id"],),
            ).fetchone()
            group["last_run"] = self._decode_run(last_run) if last_run else None
        return group

    def delete_group(self, group_id: int) -> bool:
        with self.connect() as connection:
            connection.execute("DELETE FROM sync_runs WHERE group_id = ?", (group_id,))
            cursor = connection.execute("DELETE FROM sync_groups WHERE id = ?", (group_id,))
            return cursor.rowcount > 0

    def due_group_ids(self, now: float) -> list[int]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id FROM sync_groups
                WHERE monitoring_enabled = 1 AND (next_run_at <= ? OR retry_at <= ?)
                ORDER BY COALESCE(retry_at, next_run_at)
                """,
                (now, now),
            ).fetchall()
            return [int(row["id"]) for row in rows]

    def claim_due_run(self, group_id: int, now: float) -> str | None:
        """Claim whatever is due for a group: its schedule, a retry, or nothing."""

        if self.claim_and_advance_monitor(group_id, now):
            with self.connect() as connection:
                connection.execute(
                    """
                    UPDATE sync_groups SET retry_at = NULL, retry_count = 0
                    WHERE id = ? AND (retry_at IS NOT NULL OR retry_count > 0)
                    """,
                    (group_id,),
                )
            return "schedule"
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE sync_groups SET retry_at = NULL, retry_count = retry_count + 1
                WHERE id = ? AND monitoring_enabled = 1 AND retry_at <= ?
                """,
                (group_id, now),
            )
            return "retry" if cursor.rowcount else None

    def plan_next_attempt(
        self, group_id: int, now: float, *, attempts: int, delay_minutes: int
    ) -> float | None:
        """Decide when a failed automatic run is tried again. Return None when it is not."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT monitoring_enabled, monitor_schedule_type, monitor_interval_seconds,
                       next_run_at, retry_count, consecutive_failures
                FROM sync_groups WHERE id = ?
                """,
                (group_id,),
            ).fetchone()
            if row is None or not row["monitoring_enabled"] or row["next_run_at"] is None:
                return None
            next_run_at = float(row["next_run_at"])
            interval = int(row["monitor_interval_seconds"])
            if row["monitor_schedule_type"] == "interval" and interval < MAX_FAILING_INTERVAL_SECONDS:
                # The schedule itself is the retry. Slow it down while nothing works.
                pause = min(
                    MAX_FAILING_INTERVAL_SECONDS,
                    interval * 2 ** min(int(row["consecutive_failures"]), 10),
                )
                next_run_at = max(next_run_at, now + pause)
                connection.execute(
                    "UPDATE sync_groups SET next_run_at = ? WHERE id = ?", (next_run_at, group_id)
                )
                return next_run_at
            if row["retry_count"] >= attempts:
                return None
            retry_at = now + delay_minutes * 60 * 2 ** int(row["retry_count"])
            if next_run_at <= retry_at:
                return next_run_at
            connection.execute(
                "UPDATE sync_groups SET retry_at = ? WHERE id = ?", (retry_at, group_id)
            )
            return retry_at

    def record_outcome(self, group_id: int, status: str, finished_at: float) -> None:
        """Remember how the latest run of a group ended, including runs without changes."""

        if status == "cancelled":
            # Stopping a run says nothing about the backup, so an earlier failure stays visible.
            return
        completed = status in COMPLETED_STATUSES
        failed = status in FAILED_STATUSES
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE sync_groups SET
                    last_status = ?,
                    last_finished_at = ?,
                    last_success_at = CASE WHEN ? THEN ? ELSE last_success_at END,
                    consecutive_failures = CASE
                        WHEN ? THEN 0 WHEN ? THEN consecutive_failures + 1
                        ELSE consecutive_failures END,
                    retry_at = CASE WHEN ? THEN NULL ELSE retry_at END,
                    retry_count = CASE WHEN ? THEN 0 ELSE retry_count END
                WHERE id = ?
                """,
                (
                    status, finished_at, completed, finished_at, completed, failed,
                    completed, completed, group_id,
                ),
            )

    def recover_after_restart(
        self, now: float, *, attempts: int, delay_seconds: float = 60
    ) -> tuple[int, list[str]]:
        """Close runs that were cut off and give failed automatic backups another chance."""

        with self.connect() as connection:
            interrupted = connection.execute(
                "SELECT id, group_id FROM sync_runs WHERE status = 'running'"
            ).fetchall()
            connection.execute(
                """
                UPDATE sync_runs SET status = 'interrupted', finished_at = ?, message = ?
                WHERE status = 'running'
                """,
                (now, "LocalSync or the computer stopped while this run was in progress."),
            )
            for group_id in {row["group_id"] for row in interrupted if row["group_id"]}:
                connection.execute(
                    """
                    UPDATE sync_groups SET last_status = 'interrupted', last_finished_at = ?,
                        consecutive_failures = consecutive_failures + 1
                    WHERE id = ?
                    """,
                    (now, group_id),
                )
            rows = connection.execute(
                """
                SELECT id, name FROM sync_groups
                WHERE monitoring_enabled = 1 AND retry_at IS NULL AND retry_count < ?
                    AND next_run_at > ?
                    AND last_status IN ('failed', 'partial', 'interrupted')
                    AND 'monitor' = (
                        SELECT trigger_type FROM sync_runs
                        WHERE group_id = sync_groups.id ORDER BY started_at DESC LIMIT 1
                    )
                ORDER BY id
                """,
                (attempts, now + delay_seconds),
            ).fetchall()
            for position, row in enumerate(rows):
                connection.execute(
                    "UPDATE sync_groups SET retry_at = ? WHERE id = ?",
                    (now + delay_seconds + position, row["id"]),
                )
        return len(interrupted), [row["name"] for row in rows]

    def get_alert_state(self, group_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT alert_level, alert_signature, alert_sent_at FROM sync_groups WHERE id = ?",
                (group_id,),
            ).fetchone()
        return dict(row) if row else None

    def set_alert_state(
        self, group_id: int, level: str, signature: str, sent_at: float | None
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE sync_groups SET alert_level = ?, alert_signature = ?, alert_sent_at = ?
                WHERE id = ?
                """,
                (level, signature, sent_at, group_id),
            )

    def record_shadow_copy(self, shadow: ShadowCopy) -> None:
        with self.connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO shadow_copies (id, volume, created_at) VALUES (?, ?, ?)",
                (shadow.id, shadow.volume, shadow.created_at),
            )

    def forget_shadow_copy(self, shadow_id: str) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM shadow_copies WHERE id = ?", (shadow_id,))

    def open_shadow_copies(self, *, before: float | None = None) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute(
                "SELECT id FROM shadow_copies WHERE created_at < ? ORDER BY created_at",
                (before if before is not None else float("inf"),),
            ).fetchall()
        return [row["id"] for row in rows]

    def claim_and_advance_monitor(self, group_id: int, now: float) -> bool:
        """Atomically claim a due monitor run and calculate its next run time."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT monitoring_enabled, monitor_schedule_type, monitor_weekdays_json,
                       monitor_time, monitor_interval_seconds, monitor_permanent,
                       monitor_duration_minutes, monitor_started_at, next_run_at,
                       catch_up_missed
                FROM sync_groups WHERE id = ?
                """,
                (group_id,),
            ).fetchone()
            if (
                row is None
                or not row["monitoring_enabled"]
                or row["next_run_at"] is None
                or row["next_run_at"] > now
            ):
                return False

            expires_at = None
            if not row["monitor_permanent"]:
                expires_at = row["monitor_started_at"] + row["monitor_duration_minutes"] * 60
                if now >= expires_at:
                    connection.execute(
                        """
                        UPDATE sync_groups
                        SET monitoring_enabled = 0, next_run_at = NULL, updated_at = ?
                        WHERE id = ? AND next_run_at <= ?
                        """,
                        (now, group_id, now),
                    )
                    return False

            if row["monitor_schedule_type"] == "calendar":
                # A stopped PC should not execute an old scheduled run immediately on startup
                # unless the group asks for it. Five minutes of grace still permits normal
                # scheduler delays.
                if now - row["next_run_at"] > 300 and not row["catch_up_missed"]:
                    next_run_at = next_calendar_run(
                        json.loads(row["monitor_weekdays_json"]), row["monitor_time"], now
                    )
                    if expires_at is not None:
                        next_run_at = min(next_run_at, expires_at)
                    connection.execute(
                        """
                        UPDATE sync_groups SET next_run_at = ?, updated_at = ?
                        WHERE id = ? AND monitoring_enabled = 1 AND next_run_at = ?
                        """,
                        (next_run_at, now, group_id, row["next_run_at"]),
                    )
                    return False
                next_run_at = next_calendar_run(
                    json.loads(row["monitor_weekdays_json"]), row["monitor_time"], now
                )
            else:
                next_run_at = now + row["monitor_interval_seconds"]
            if expires_at is not None:
                next_run_at = min(next_run_at, expires_at)
            cursor = connection.execute(
                """
                UPDATE sync_groups SET next_run_at = ?, updated_at = ?
                WHERE id = ? AND monitoring_enabled = 1 AND next_run_at <= ?
                """,
                (next_run_at, now, group_id, now),
            )
            return cursor.rowcount > 0

    def start_run(
        self, group_id: int, group_name: str, trigger_type: str, *, attempt: int = 1
    ) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO sync_runs
                    (group_id, group_name, trigger_type, status, started_at, attempt)
                VALUES (?, ?, ?, 'running', ?, ?)
                """,
                (group_id, group_name, trigger_type, time.time(), attempt),
            )
            return int(cursor.lastrowid)

    def previous_result(self, group_id: int, run_id: int) -> tuple[str, str | None] | None:
        """Return status and message of the stored run before the given one."""

        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT status, message FROM sync_runs WHERE group_id = ? AND id < ?
                ORDER BY id DESC LIMIT 1
                """,
                (group_id, run_id),
            ).fetchone()
        return (row["status"], row["message"]) if row else None

    def delete_run(self, run_id: int) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM sync_runs WHERE id = ?", (run_id,))

    def finish_run(
        self,
        run_id: int,
        status: str,
        *,
        summary: dict[str, int] | None = None,
        message: str | None = None,
        operations: list[dict[str, Any]] | None = None,
        conflicts: list[dict[str, Any]] | None = None,
        warnings: list[str] | None = None,
        failures: list[dict[str, Any]] | None = None,
    ) -> None:
        maximum_details = self.get_settings()["max_logged_operations"]
        operation_items = operations or []
        conflict_items = conflicts or []
        kept_operations = operation_items[:maximum_details]
        remaining_capacity = max(0, maximum_details - len(kept_operations))
        kept_conflicts = conflict_items[:remaining_capacity]
        details_omitted = (
            len(operation_items) + len(conflict_items) - len(kept_operations) - len(kept_conflicts)
        )
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE sync_runs
                SET status = ?, finished_at = ?, summary_json = ?, message = ?,
                    operations_json = ?, conflicts_json = ?, warnings_json = ?,
                    failures_json = ?, details_omitted = ?
                WHERE id = ?
                """,
                (
                    status,
                    time.time(),
                    json.dumps(summary) if summary is not None else None,
                    message,
                    json.dumps(kept_operations),
                    json.dumps(kept_conflicts),
                    json.dumps(warnings or []),
                    json.dumps(failures or []),
                    details_omitted,
                    run_id,
                ),
            )

    def recent_runs(
        self,
        group_id: int,
        limit: int | None = None,
        *,
        page: int = 1,
        page_size: int = 10,
    ) -> dict[str, Any] | list[dict[str, Any]]:
        """Return paginated runs, with compatibility for the v2 ``limit`` call.

        An older hot-reloaded route called ``recent_runs(group_id, limit)`` and
        expected a plain list. Keeping that form functional prevents a mixed
        reload from producing a noisy TypeError while v3 uses pagination.
        """

        legacy_list_response = limit is not None
        if limit is not None:
            page = 1
            page_size = limit
        offset = (page - 1) * page_size
        with self.connect() as connection:
            total = connection.execute(
                "SELECT COUNT(*) FROM sync_runs WHERE group_id = ?", (group_id,)
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT {RUN_LIST_COLUMNS} FROM sync_runs WHERE group_id = ?
                ORDER BY started_at DESC LIMIT ? OFFSET ?
                """,
                (group_id, page_size, offset),
            ).fetchall()
        result = {
            "items": [self._decode_run(row) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
            "pages": max(1, (total + page_size - 1) // page_size),
        }
        return result["items"] if legacy_list_response else result

    def get_run(self, group_id: int, run_id: int) -> dict[str, Any] | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM sync_runs WHERE id = ? AND group_id = ?", (run_id, group_id)
            ).fetchone()
        return self._decode_run(row, include_details=True) if row else None

    @staticmethod
    def _decode_run(row: sqlite3.Row, *, include_details: bool = False) -> dict[str, Any]:
        decoded = {
            "id": row["id"],
            "group_id": row["group_id"],
            "group_name": row["group_name"],
            "trigger_type": row["trigger_type"],
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "summary": json.loads(row["summary_json"]) if row["summary_json"] else None,
            "message": row["message"],
            "attempt": row["attempt"],
        }
        if include_details:
            decoded.update(
                {
                    "operations": json.loads(row["operations_json"] or "[]"),
                    "conflicts": json.loads(row["conflicts_json"] or "[]"),
                    "warnings": json.loads(row["warnings_json"] or "[]"),
                    "failures": json.loads(row["failures_json"] or "[]"),
                    "details_omitted": row["details_omitted"],
                }
            )
        return decoded
