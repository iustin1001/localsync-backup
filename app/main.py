"""FastAPI web application for LocalSync."""

from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
from datetime import datetime
import json
import os
from pathlib import Path
import re
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator, model_validator

from .database import Database, DatabaseError
from .directory_browser import DirectoryBrowserError, browse_directories
from .group_service import GroupBusyError, build_group_plan, run_saved_group
from .monitoring import MonitoringService
from .notifications import (
    StorageAlertService,
    TelegramNotificationError,
    send_telegram_message,
)
from .progress import progress_tracker
from .storage_dashboard import StorageDashboard
from .sftp_sync import parse_sftp_uri, probe_host_key, test_sftp_connection
from .sync_engine import (
    SyncError,
    execute_plan,
    normalize_group_roots,
    normalize_roots,
    plan_one_way,
    plan_two_way,
)


APP_DIR = Path(__file__).resolve().parent
STATIC_DIR = APP_DIR / "static"
DEFAULT_DATABASE_PATH = APP_DIR.parent / "data" / "localsync.db"
DATABASE_PATH = Path(os.environ.get("LOCALSYNC_DATABASE_PATH", DEFAULT_DATABASE_PATH))
MAX_RETURNED_ITEMS = 2500

database = Database(DATABASE_PATH)
storage_dashboard = StorageDashboard()


@asynccontextmanager
async def lifespan(application: FastAPI):
    database.initialize()
    monitor = MonitoringService(database)
    storage_alerts = StorageAlertService(database, storage_dashboard)
    application.state.monitoring_service = monitor
    application.state.storage_alert_service = storage_alerts
    monitor.start()
    storage_alerts.start()
    try:
        yield
    finally:
        storage_alerts.stop()
        monitor.stop()


app = FastAPI(
    title="LocalSync",
    description="Synchronize named groups of directories on the computer running this server.",
    version="3.0.0",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

SESSION_COOKIE = "localsync_session"
PUBLIC_API_PATHS = {
    "/api/health",
    "/api/auth/status",
    "/api/auth/setup",
    "/api/auth/login",
}


@app.middleware("http")
async def require_authentication(request: Request, call_next):
    if request.url.path.startswith("/api/") and request.url.path not in PUBLIC_API_PATHS:
        user = database.get_session_user(request.cookies.get(SESSION_COOKIE))
        if user is None:
            return JSONResponse(status_code=401, content={"detail": "Authentication required."})
        request.state.user = user
    response = await call_next(request)
    if request.url.path in {"/", "/admin"} or request.url.path.startswith("/static/"):
        # LocalSync is updated in place. Prevent a browser from pairing a new
        # HTML form with an older cached JavaScript bundle after a restart.
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


class SyncRequest(BaseModel):
    """Backward-compatible two-path request model."""

    directory_a: str = Field(min_length=1, max_length=4096)
    directory_b: str = Field(min_length=1, max_length=4096)
    mode: Literal["a_to_b", "b_to_a", "two_way"] = "a_to_b"
    delete_extras: bool = False
    confirm_deletions: bool = False
    conflict_policy: Literal["newer", "a_wins", "b_wins"] = "newer"
    exclusions: list[str] = Field(default_factory=list, max_length=100)

    @field_validator("directory_a", "directory_b")
    @classmethod
    def path_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Directory path cannot be blank")
        return value.strip()

    @field_validator("exclusions")
    @classmethod
    def clean_exclusions(cls, values: list[str]) -> list[str]:
        return [value.strip() for value in values if value.strip()]


class GroupPayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    paths_a: list[str] = Field(min_length=1, max_length=20)
    paths_b: list[str] = Field(min_length=1, max_length=20)
    mode: Literal["a_to_b", "b_to_a", "two_way"] = "a_to_b"
    delete_extras: bool = False
    conflict_policy: Literal["newer", "a_wins", "b_wins"] = "newer"
    exclusions: list[str] = Field(default_factory=list, max_length=100)
    monitoring_enabled: bool = False
    monitor_schedule_type: Literal["interval", "calendar"] = "interval"
    monitor_weekdays: list[int] = Field(default_factory=lambda: list(range(7)), max_length=7)
    monitor_time: str = "02:00"
    monitor_interval_seconds: int = Field(default=10, ge=2, le=86400)
    monitor_permanent: bool = True
    monitor_duration_minutes: int = Field(default=60, ge=1, le=525600)
    monitor_confirm_deletions: bool = False

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Group name cannot be blank")
        return value

    @field_validator("paths_a", "paths_b")
    @classmethod
    def clean_paths(cls, values: list[str]) -> list[str]:
        cleaned = [value.strip() for value in values]
        if any(not value for value in cleaned):
            raise ValueError("Directory paths cannot be blank")
        return cleaned

    @field_validator("exclusions")
    @classmethod
    def clean_group_exclusions(cls, values: list[str]) -> list[str]:
        return [value.strip() for value in values if value.strip()]

    @field_validator("monitor_weekdays")
    @classmethod
    def clean_monitor_weekdays(cls, values: list[int]) -> list[int]:
        if any(value < 0 or value > 6 for value in values):
            raise ValueError("Monitoring weekdays must be between Monday (0) and Sunday (6).")
        return sorted(set(values))

    @field_validator("monitor_time")
    @classmethod
    def clean_monitor_time(cls, value: str) -> str:
        try:
            parsed = datetime.strptime(value.strip(), "%H:%M")
        except ValueError as exc:
            raise ValueError("Monitoring time must use the HH:MM format.") from exc
        return parsed.strftime("%H:%M")

    @model_validator(mode="after")
    def validate_group_semantics(self):
        if self.mode == "a_to_b" and len(self.paths_a) != 1:
            raise ValueError("A → B groups require exactly one Directory A source.")
        if self.mode == "b_to_a" and len(self.paths_b) != 1:
            raise ValueError("B → A groups require exactly one Directory B source.")
        if self.mode == "two_way" and self.delete_extras:
            raise ValueError("Mirror deletion is available only for one-way groups.")
        if self.monitor_schedule_type == "calendar" and not self.monitor_weekdays:
            raise ValueError("Select at least one day for calendar monitoring.")
        if self.monitoring_enabled and self.delete_extras and not self.monitor_confirm_deletions:
            raise ValueError("Confirm monitored mirror deletions before enabling monitoring.")
        return self


class PathRequest(BaseModel):
    path: str = Field(min_length=1, max_length=4096)


class DirectoryBrowserRequest(BaseModel):
    path: str | None = Field(default=None, max_length=4096)


class RunRequest(BaseModel):
    confirm_deletions: bool = False


class CredentialsPayload(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=8, max_length=256)

    @field_validator("username")
    @classmethod
    def clean_username(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Username cannot be blank")
        return value


class AdminSettingsPayload(BaseModel):
    history_retention_days: int = Field(ge=1, le=3650)
    session_duration_hours: int = Field(ge=1, le=8760)
    default_history_page_size: Literal[10, 40, 100] = 10
    default_monitor_interval_seconds: int = Field(ge=2, le=86400)
    max_logged_operations: int = Field(ge=100, le=100000)
    preview_timeout_seconds: int = Field(ge=10, le=3600)
    storage_temperature_warning_c: int = Field(default=55, ge=20, le=100)
    storage_temperature_critical_c: int = Field(default=65, ge=21, le=110)
    storage_temperature_ssd_warning_c: int = Field(default=55, ge=20, le=100)
    storage_temperature_ssd_critical_c: int = Field(default=65, ge=21, le=110)
    storage_temperature_hdd_warning_c: int = Field(default=55, ge=20, le=100)
    storage_temperature_hdd_critical_c: int = Field(default=65, ge=21, le=110)
    storage_wear_warning_percent: int = Field(default=80, ge=1, le=99)
    storage_wear_critical_percent: int = Field(default=95, ge=2, le=100)
    storage_used_warning_percent: int = Field(default=90, ge=1, le=99)
    storage_used_critical_percent: int = Field(default=97, ge=2, le=100)
    storage_error_warning_count: int = Field(default=1, ge=1, le=1000000000)
    storage_alert_check_interval_seconds: int = Field(default=60, ge=10, le=86400)

    @model_validator(mode="after")
    def validate_storage_thresholds(self):
        pairs = [
            (
                self.storage_temperature_ssd_warning_c,
                self.storage_temperature_ssd_critical_c,
                "SSD temperature",
            ),
            (
                self.storage_temperature_hdd_warning_c,
                self.storage_temperature_hdd_critical_c,
                "HDD temperature",
            ),
            (
                self.storage_temperature_warning_c,
                self.storage_temperature_critical_c,
                "other-disk temperature",
            ),
            (self.storage_wear_warning_percent, self.storage_wear_critical_percent, "wear"),
            (self.storage_used_warning_percent, self.storage_used_critical_percent, "used-space"),
        ]
        for warning, critical, label in pairs:
            if warning >= critical:
                raise ValueError(f"The {label} warning threshold must be lower than its critical threshold.")
        return self


class TelegramSettingsPayload(BaseModel):
    enabled: bool = False
    bot_token: str | None = Field(default=None, max_length=256)
    chat_id: str = Field(default="", max_length=128)
    notify_storage_alerts: bool = True
    notify_recovery: bool = True
    notify_sync_failures: bool = True
    notify_sync_warnings: bool = True
    notify_sync_success: bool = False
    clear_bot_token: bool = False

    @field_validator("bot_token")
    @classmethod
    def clean_bot_token(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        value = value.strip()
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]+", value):
            raise ValueError("The Telegram bot token format is invalid.")
        return value

    @field_validator("chat_id")
    @classmethod
    def clean_chat_id(cls, value: str) -> str:
        return value.strip()


class RemoteEndpointPayload(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    username: str = Field(min_length=1, max_length=255)
    auth_type: Literal["password", "private_key", "agent"] = "password"
    password: str | None = Field(default=None, max_length=1024)
    private_key_path: str = Field(default="", max_length=4096)
    private_key_passphrase: str | None = Field(default=None, max_length=1024)
    host_key_fingerprint: str = Field(min_length=1, max_length=256)
    timeout_seconds: int = Field(default=15, ge=3, le=120)
    max_retries: int = Field(default=2, ge=0, le=10)
    bandwidth_limit_kbps: int = Field(default=0, ge=0, le=10000000)
    clear_password: bool = False
    clear_private_key_passphrase: bool = False

    @field_validator("name", "host", "username", "private_key_path", "host_key_fingerprint")
    @classmethod
    def clean_remote_text(cls, value: str) -> str:
        return value.strip()

    @field_validator("password", "private_key_passphrase")
    @classmethod
    def clean_optional_secret(cls, value: str | None) -> str | None:
        return value if value else None

    @model_validator(mode="after")
    def validate_remote_auth(self):
        if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]+", self.host_key_fingerprint):
            raise ValueError("Use an SHA256 host-key fingerprint returned by the probe action.")
        if self.auth_type == "private_key" and not self.private_key_path:
            raise ValueError("Private-key authentication requires a key-file path.")
        return self


class HostKeyProbePayload(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=22, ge=1, le=65535)
    timeout_seconds: int = Field(default=10, ge=3, le=120)


class RemoteConnectionTestPayload(BaseModel):
    remote_path: str | None = Field(default=None, max_length=4096)


class UpdateCredentialsPayload(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    username: str = Field(min_length=1, max_length=80)
    new_password: str | None = Field(default=None, min_length=8, max_length=256)

    @field_validator("username")
    @classmethod
    def clean_updated_username(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Username cannot be blank")
        return value


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/admin", include_in_schema=False)
def admin_page() -> FileResponse:
    return FileResponse(STATIC_DIR / "admin.html")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _set_session_cookie(response: Response, token: str, duration_hours: int) -> None:
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=duration_hours * 3600,
        httponly=True,
        samesite="strict",
        secure=False,
        path="/",
    )


@app.get("/api/auth/status")
def auth_status(request: Request):
    setup_required = database.setup_required()
    user = None if setup_required else database.get_session_user(
        request.cookies.get(SESSION_COOKIE)
    )
    return {
        "setup_required": setup_required,
        "authenticated": user is not None,
        "user": {"id": user["id"], "username": user["username"]} if user else None,
    }


@app.post("/api/auth/setup")
def setup_admin(payload: CredentialsPayload, response: Response):
    try:
        user = database.create_initial_admin(payload.username, payload.password)
        duration = database.get_settings()["session_duration_hours"]
        token = database.create_session(user["id"], duration)
        _set_session_cookie(response, token, duration)
        return {"user": user}
    except DatabaseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/auth/login")
def login(payload: CredentialsPayload, response: Response):
    user = database.authenticate_admin(payload.username, payload.password)
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid username or password.")
    duration = database.get_settings()["session_duration_hours"]
    token = database.create_session(user["id"], duration)
    _set_session_cookie(response, token, duration)
    return {"user": user}


@app.post("/api/auth/logout", status_code=204)
def logout(request: Request, response: Response) -> None:
    database.delete_session(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE, path="/")


@app.get("/api/config")
def app_config():
    settings = database.get_settings()
    return {
        "default_history_page_size": settings["default_history_page_size"],
        "default_monitor_interval_seconds": settings["default_monitor_interval_seconds"],
        "preview_timeout_seconds": settings["preview_timeout_seconds"],
    }


@app.get("/api/admin/settings")
def admin_settings():
    return database.get_settings()


@app.put("/api/admin/settings")
def update_admin_settings(payload: AdminSettingsPayload):
    return database.update_settings(payload.model_dump())


@app.get("/api/admin/telegram")
def telegram_settings():
    return database.get_telegram_settings()


@app.put("/api/admin/telegram")
def update_telegram_settings(payload: TelegramSettingsPayload):
    current = database.get_telegram_settings(include_token=True)
    token = "" if payload.clear_bot_token else (payload.bot_token or current.get("bot_token", ""))
    if payload.enabled and (not token or not payload.chat_id):
        raise HTTPException(
            status_code=400,
            detail="Save a Telegram bot token and chat ID before enabling notifications.",
        )
    values = payload.model_dump()
    values["bot_token"] = payload.bot_token
    return database.update_telegram_settings(values)


@app.post("/api/admin/telegram/test")
def test_telegram_notification():
    settings = database.get_telegram_settings(include_token=True)
    if not settings.get("bot_token") or not settings.get("chat_id"):
        raise HTTPException(
            status_code=400, detail="Save a Telegram bot token and chat ID first."
        )
    try:
        send_telegram_message(
            settings["bot_token"],
            settings["chat_id"],
            "LocalSync test notification: Telegram delivery is configured correctly.",
        )
        return {"sent": True}
    except TelegramNotificationError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/api/remote-endpoints")
def list_remote_endpoints():
    return database.list_remote_endpoints()


@app.post("/api/remote-endpoints", status_code=201)
def create_remote_endpoint(payload: RemoteEndpointPayload):
    if payload.auth_type == "password" and not payload.password:
        raise HTTPException(status_code=400, detail="Password authentication requires a password.")
    try:
        return database.create_remote_endpoint(payload.model_dump())
    except DatabaseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/remote-endpoints/{endpoint_id}")
def update_remote_endpoint(endpoint_id: int, payload: RemoteEndpointPayload):
    existing = database.get_remote_endpoint(endpoint_id)
    if existing is None:
        raise HTTPException(status_code=404, detail="Remote endpoint was not found.")
    if (
        payload.auth_type == "password"
        and not payload.password
        and (payload.clear_password or not existing["password_configured"])
    ):
        raise HTTPException(status_code=400, detail="Password authentication requires a password.")
    try:
        endpoint = database.update_remote_endpoint(endpoint_id, payload.model_dump())
        assert endpoint is not None
        return endpoint
    except DatabaseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/remote-endpoints/{endpoint_id}", status_code=204)
def delete_remote_endpoint(endpoint_id: int) -> None:
    try:
        if not database.delete_remote_endpoint(endpoint_id):
            raise HTTPException(status_code=404, detail="Remote endpoint was not found.")
    except DatabaseError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/api/remote-endpoints/probe-host-key")
def probe_remote_host_key(payload: HostKeyProbePayload):
    try:
        return probe_host_key(payload.host.strip(), payload.port, payload.timeout_seconds)
    except SyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/remote-endpoints/{endpoint_id}/test")
def test_remote_endpoint(endpoint_id: int, payload: RemoteConnectionTestPayload):
    endpoint = database.get_remote_endpoint(endpoint_id, include_secrets=True)
    if endpoint is None:
        raise HTTPException(status_code=404, detail="Remote endpoint was not found.")
    try:
        return test_sftp_connection(endpoint, payload.remote_path)
    except SyncError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.put("/api/admin/credentials")
def update_admin_credentials(payload: UpdateCredentialsPayload, request: Request, response: Response):
    try:
        database.update_admin_credentials(
            request.state.user["id"],
            payload.current_password,
            payload.username,
            payload.new_password,
        )
        response.delete_cookie(SESSION_COOKIE, path="/")
        return {"reauthentication_required": True}
    except DatabaseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/path-info")
def path_info(request: PathRequest) -> dict[str, object]:
    path = Path(request.path).expanduser().resolve()
    return {"path": str(path), "exists": path.exists(), "is_directory": path.is_dir()}


@app.post("/api/browse-directories")
def browse_server_directories(request: DirectoryBrowserRequest) -> dict[str, object]:
    try:
        return browse_directories(request.path)
    except DirectoryBrowserError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _validate_group_paths(payload: GroupPayload) -> None:
    remote_a = [value for value in payload.paths_a if parse_sftp_uri(value)]
    remote_b = [value for value in payload.paths_b if parse_sftp_uri(value)]
    if remote_a or (remote_b and payload.mode == "two_way"):
        raise SyncError(
            "SFTP is supported as an A → B destination or as the B source in B → A groups."
        )
    local_a = [value for value in payload.paths_a if not parse_sftp_uri(value)]
    local_b = [value for value in payload.paths_b if not parse_sftp_uri(value)]
    normalize_group_roots(local_a, local_b)
    for value in remote_b:
        parsed = parse_sftp_uri(value)
        assert parsed is not None
        if database.get_remote_endpoint(parsed[0]) is None:
            raise SyncError(f"SFTP endpoint {parsed[0]} does not exist.")


@app.get("/api/groups")
def list_groups() -> list[dict[str, object]]:
    return database.list_groups()


@app.get("/api/storage")
def storage_status(refresh: bool = False):
    settings = database.get_settings()
    return storage_dashboard.snapshot(
        database.list_groups(), thresholds=settings, force=refresh
    )


@app.post("/api/groups", status_code=201)
def create_group(payload: GroupPayload):
    try:
        _validate_group_paths(payload)
        return database.create_group(payload.model_dump())
    except (SyncError, DatabaseError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/groups/{group_id}")
def get_group(group_id: int):
    group = database.get_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Synchronization group was not found.")
    return group


@app.put("/api/groups/{group_id}")
def update_group(group_id: int, payload: GroupPayload):
    try:
        _validate_group_paths(payload)
        group = database.update_group(group_id, payload.model_dump())
        if group is None:
            raise HTTPException(status_code=404, detail="Synchronization group was not found.")
        return group
    except (SyncError, DatabaseError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/groups/{group_id}", status_code=204)
def delete_group(group_id: int) -> None:
    if not database.delete_group(group_id):
        raise HTTPException(status_code=404, detail="Synchronization group was not found.")


def _plan_response(
    roots_a: list[Path],
    roots_b: list[Path],
    plan,
    *,
    dry_run: bool,
    warnings: list[str] | None = None,
):
    returned_operations = plan.operations[:MAX_RETURNED_ITEMS]
    returned_conflicts = plan.conflicts[:MAX_RETURNED_ITEMS]
    return {
        "dry_run": dry_run,
        "paths_a": [str(root) for root in roots_a],
        "paths_b": [str(root) for root in roots_b],
        "summary": plan.summary,
        "operations": [operation.to_dict() for operation in returned_operations],
        "conflicts": [conflict.to_dict() for conflict in returned_conflicts],
        "items_omitted": max(0, len(plan.operations) - len(returned_operations))
        + max(0, len(plan.conflicts) - len(returned_conflicts)),
        "warnings": warnings or [],
    }


@app.post("/api/groups/{group_id}/preview")
def preview_group(group_id: int):
    group = database.get_group(group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Synchronization group was not found.")
    try:
        timeout = database.get_settings()["preview_timeout_seconds"]
        roots_a, roots_b, plan = build_group_plan(
            group, database=database, deadline=time.monotonic() + timeout
        )
        return _plan_response(roots_a, roots_b, plan, dry_run=True)
    except SyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/groups/{group_id}/sync")
def sync_group(group_id: int, request: RunRequest):
    try:
        _, roots_a, roots_b, plan, warnings = run_saved_group(
            database,
            group_id,
            trigger_type="manual",
            confirm_deletions=request.confirm_deletions,
        )
        return _plan_response(roots_a, roots_b, plan, dry_run=False, warnings=warnings)
    except GroupBusyError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SyncError as exc:
        status = 404 if "not found" in str(exc).lower() else 400
        raise HTTPException(status_code=status, detail=str(exc)) from exc


@app.get("/api/groups/{group_id}/progress")
def group_progress(group_id: int):
    if database.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail="Synchronization group was not found.")
    return progress_tracker.get(group_id)


@app.get("/api/groups/{group_id}/events", include_in_schema=False)
async def group_progress_events(group_id: int, request: Request):
    if database.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail="Synchronization group was not found.")

    async def event_stream():
        last_version = -1
        last_keepalive = time.monotonic()
        stream_deadline = time.monotonic() + 60
        while time.monotonic() < stream_deadline:
            if await request.is_disconnected():
                break
            state = progress_tracker.get(group_id)
            if state["version"] != last_version:
                last_version = state["version"]
                yield f"event: progress\ndata: {json.dumps(state, separators=(',', ':'))}\n\n"
                last_keepalive = time.monotonic()
            elif time.monotonic() - last_keepalive >= 10:
                yield ": keepalive\n\n"
                last_keepalive = time.monotonic()
            await asyncio.sleep(0.25)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/groups/{group_id}/runs")
def group_runs(
    group_id: int,
    page: int = Query(default=1, ge=1),
    page_size: int | None = Query(default=None),
):
    if database.get_group(group_id) is None:
        raise HTTPException(status_code=404, detail="Synchronization group was not found.")
    selected_size = page_size or database.get_settings()["default_history_page_size"]
    if selected_size not in {10, 40, 100}:
        raise HTTPException(status_code=400, detail="Page size must be 10, 40, or 100.")
    result = database.recent_runs(group_id, page=page, page_size=selected_size)
    if page > result["pages"] and result["total"]:
        raise HTTPException(status_code=404, detail="History page was not found.")
    return result


@app.get("/api/groups/{group_id}/runs/{run_id}")
def group_run_detail(group_id: int, run_id: int):
    run = database.get_run(group_id, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Synchronization run was not found.")
    return run


# The original two-directory endpoints remain available for API compatibility.
def _build_legacy_plan(request: SyncRequest, *, deadline: float | None = None):
    root_a, root_b = normalize_roots(request.directory_a, request.directory_b)
    if request.mode == "a_to_b":
        plan = plan_one_way(
            root_a,
            root_b,
            delete_extras=request.delete_extras,
            exclusions=request.exclusions,
            deadline=deadline,
        )
    elif request.mode == "b_to_a":
        plan = plan_one_way(
            root_b,
            root_a,
            delete_extras=request.delete_extras,
            exclusions=request.exclusions,
            deadline=deadline,
        )
    else:
        plan = plan_two_way(
            root_a,
            root_b,
            conflict_policy=request.conflict_policy,
            exclusions=request.exclusions,
            deadline=deadline,
        )
    return root_a, root_b, plan


def _legacy_response(root_a: Path, root_b: Path, plan, *, dry_run: bool, warnings=None):
    response = _plan_response([root_a], [root_b], plan, dry_run=dry_run, warnings=warnings)
    response["directory_a"] = str(root_a)
    response["directory_b"] = str(root_b)
    return response


@app.post("/api/preview")
def preview(request: SyncRequest):
    try:
        timeout = database.get_settings()["preview_timeout_seconds"]
        root_a, root_b, plan = _build_legacy_plan(
            request, deadline=time.monotonic() + timeout
        )
        return _legacy_response(root_a, root_b, plan, dry_run=True)
    except SyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/sync")
def sync(request: SyncRequest):
    try:
        root_a, root_b, plan = _build_legacy_plan(request)
        has_deletions = any(operation.action.startswith("delete_") for operation in plan.operations)
        if has_deletions and not request.confirm_deletions:
            raise SyncError("Deletion confirmation is required before mirror operations can run.")
        warnings = execute_plan(plan)
        return _legacy_response(root_a, root_b, plan, dry_run=False, warnings=warnings)
    except SyncError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
