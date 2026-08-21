#!/usr/bin/env bash
# Manage LocalSync as a per-user systemd service on Ubuntu and similar Linux systems.

set -Eeuo pipefail

SERVICE_NAME="localsync.service"
INSTALL_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
PROJECT_DIR="$(cd -- "$INSTALL_DIR/../.." && pwd -P)"
VENV_DIR="$PROJECT_DIR/.venv-linux"
VENV_PYTHON="$VENV_DIR/bin/python"
RUN_SCRIPT="$PROJECT_DIR/run.py"
REQUIREMENTS_FILE="$PROJECT_DIR/requirements.txt"
SYSTEMD_USER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_FILE="$SYSTEMD_USER_DIR/$SERVICE_NAME"
HEALTH_URL="http://127.0.0.1:8082/api/health"
CURRENT_USER="$(id -un)"

heading() {
  printf '%s\n' "============================================================"
  printf ' LocalSync - Linux %s\n' "$1"
  printf '%s\n\n' "============================================================"
}

fail() {
  printf '[ERROR] %s\n' "$1" >&2
  exit 1
}

require_regular_user() {
  if [[ "${EUID:-$(id -u)}" -eq 0 && "$CURRENT_USER" == "root" ]]; then
    fail "Run this script as the Linux user that should own LocalSync, not with sudo. The script requests sudo only if boot-time user lingering must be enabled."
  fi
}

preflight() {
  heading "dependency check"
  printf '%s\n' "[1/5] Checking project files..."
  [[ -f "$RUN_SCRIPT" ]] || fail "LocalSync was not found at $RUN_SCRIPT"
  [[ -f "$REQUIREMENTS_FILE" ]] || fail "requirements.txt was not found at $REQUIREMENTS_FILE"

  printf '%s\n' "[2/5] Checking Python 3.10 or newer..."
  command -v python3 >/dev/null 2>&1 || fail "python3 is not installed. On Ubuntu run: sudo apt install python3 python3-venv python3-pip"
  python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' \
    || fail "Python 3.10 or newer is required."
  python3 --version

  printf '%s\n' "[3/5] Checking the Linux virtual environment..."
  if [[ ! -x "$VENV_PYTHON" ]]; then
    printf '%s\n' "      Creating $VENV_DIR ..."
    if ! python3 -m venv "$VENV_DIR"; then
      fail "Python could not create the virtual environment. On Ubuntu run: sudo apt install python3-venv python3-pip"
    fi
  fi
  "$VENV_PYTHON" -m pip --version >/dev/null 2>&1 \
    || fail "pip is missing from $VENV_DIR. Install python3-venv and recreate .venv-linux."

  printf '%s\n' "[4/5] Installing or verifying requirements.txt..."
  if ! "$VENV_PYTHON" -m pip install --disable-pip-version-check --no-input --quiet -r "$REQUIREMENTS_FILE"; then
    fail "Dependency installation failed. Retry with: $VENV_PYTHON -m pip install -r $REQUIREMENTS_FILE"
  fi

  printf '%s\n' "[5/5] Validating LocalSync..."
  (
    cd -- "$PROJECT_DIR"
    "$VENV_PYTHON" -c 'import fastapi, uvicorn, paramiko, cryptography; from app.main import app; print("      FastAPI, Uvicorn, Paramiko, cryptography, and LocalSync are ready.")'
  ) || fail "LocalSync could not be imported. Run the command above without --quiet to inspect the dependency error."

  if "$VENV_PYTHON" -c 'import tkinter' >/dev/null 2>&1; then
    printf '%s\n' "      tkinter is installed for the optional native folder chooser."
  else
    printf '%s\n' "[NOTICE] tkinter is not installed. Synchronization works, but Browse requires typed paths."
    printf '%s\n' "         On Ubuntu install it with: sudo apt install python3-tk"
  fi
  printf '%s\n' "[NOTICE] Synchronization and capacity checks work on Linux; detailed physical-disk telemetry is currently Windows-specific."
  printf '\n%s\n' "LocalSync dependency preflight completed successfully."
}

require_user_systemd() {
  command -v systemctl >/dev/null 2>&1 \
    || fail "systemd is required. These scripts support Ubuntu/systemd distributions."
  if ! systemctl --user show-environment >/dev/null 2>&1; then
    fail "The per-user systemd manager is unavailable. Log in normally as $CURRENT_USER, then retry without sudo."
  fi
}

systemd_quote() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  value="${value//%/%%}"
  printf '"%s"' "$value"
}

write_unit() {
  mkdir -p -- "$SYSTEMD_USER_DIR" "$PROJECT_DIR/data"
  chmod 700 "$PROJECT_DIR/data" 2>/dev/null || true
  local temporary
  temporary="$(mktemp "$SYSTEMD_USER_DIR/.localsync.service.XXXXXX")"
  {
    printf '%s\n' '[Unit]'
    printf '%s\n' 'Description=LocalSync directory synchronization service'
    printf '%s\n\n' 'After=default.target'
    printf '%s\n' '[Service]'
    printf 'Type=simple\nWorkingDirectory=%s\n' "$(systemd_quote "$PROJECT_DIR")"
    printf 'ExecStart=%s %s\n' "$(systemd_quote "$VENV_PYTHON")" "$(systemd_quote "$RUN_SCRIPT")"
    printf '%s\n' 'Restart=on-failure' 'RestartSec=5' 'TimeoutStopSec=30' 'KillSignal=SIGINT'
    printf '%s\n' 'Environment=PYTHONUNBUFFERED=1' 'UMask=0077'
    printf '%s\n' 'PassEnvironment=DISPLAY WAYLAND_DISPLAY XAUTHORITY DBUS_SESSION_BUS_ADDRESS'
    printf '%s\n\n' 'NoNewPrivileges=true'
    printf '%s\n' '[Install]' 'WantedBy=default.target'
  } > "$temporary"
  chmod 600 "$temporary"
  mv -f -- "$temporary" "$UNIT_FILE"
}

import_desktop_environment() {
  local names=()
  [[ -n "${DISPLAY:-}" ]] && names+=(DISPLAY)
  [[ -n "${WAYLAND_DISPLAY:-}" ]] && names+=(WAYLAND_DISPLAY)
  [[ -n "${XAUTHORITY:-}" ]] && names+=(XAUTHORITY)
  [[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ]] && names+=(DBUS_SESSION_BUS_ADDRESS)
  if (( ${#names[@]} )); then
    systemctl --user import-environment "${names[@]}" >/dev/null 2>&1 || true
  fi
}

health_check_once() {
  "$VENV_PYTHON" - "$HEALTH_URL" >/dev/null 2>&1 <<'PY'
import json
import sys
from urllib.request import urlopen

with urlopen(sys.argv[1], timeout=1) as response:
    payload = json.loads(response.read().decode("utf-8"))
raise SystemExit(0 if payload.get("status") == "ok" else 1)
PY
}

wait_for_health() {
  local attempt
  for ((attempt = 1; attempt <= 40; attempt++)); do
    health_check_once && return 0
    sleep 0.25
  done
  return 1
}

show_failure() {
  printf '\n%s\n' "Recent service status:"
  systemctl --user status "$SERVICE_NAME" --no-pager --lines=20 || true
  printf '\n%s\n' "Recent LocalSync logs:"
  journalctl --user-unit="$SERVICE_NAME" --no-pager -n 40 || true
}

enable_boot_linger() {
  command -v loginctl >/dev/null 2>&1 || {
    printf '%s\n' "[NOTICE] loginctl is unavailable. LocalSync will start when $CURRENT_USER signs in."
    return
  }
  if [[ "$(loginctl show-user "$CURRENT_USER" -p Linger --value 2>/dev/null || true)" == "yes" ]]; then
    printf '%s\n' "      Boot-time user service startup is already enabled."
    return
  fi
  printf '%s\n' "      Enabling boot-time startup for user $CURRENT_USER ..."
  if loginctl enable-linger "$CURRENT_USER" >/dev/null 2>&1; then
    printf '%s\n' "      User lingering enabled."
    return
  fi
  if command -v sudo >/dev/null 2>&1 && [[ -t 0 ]]; then
    if sudo loginctl enable-linger "$CURRENT_USER"; then
      printf '%s\n' "      User lingering enabled."
      return
    fi
  fi
  printf '%s\n' "[NOTICE] The service is enabled and running, but this account cannot enable boot-time lingering automatically."
  printf '%s\n' "         Run once as an administrator: sudo loginctl enable-linger $CURRENT_USER"
  printf '%s\n' "         Without lingering, LocalSync starts when this user signs in."
}

enable_service() {
  require_regular_user
  preflight
  require_user_systemd
  printf '\n%s\n' "Installing the per-user systemd service..."
  write_unit
  import_desktop_environment
  systemctl --user daemon-reload
  systemctl --user enable "$SERVICE_NAME" >/dev/null
  if ! systemctl --user restart "$SERVICE_NAME"; then
    show_failure
    fail "LocalSync could not be started."
  fi
  if ! wait_for_health; then
    show_failure
    fail "LocalSync did not become healthy at $HEALTH_URL"
  fi
  enable_boot_linger
  printf '\n%s\n' "LocalSync is enabled, running, and healthy."
  printf '%s\n' "Open http://127.0.0.1:8082"
  printf '%s\n' "Logs: journalctl --user-unit=$SERVICE_NAME -f"
}

restart_service() {
  require_regular_user
  preflight
  require_user_systemd
  [[ -f "$UNIT_FILE" ]] || fail "The service is not installed. Run: bash $INSTALL_DIR/LocalSync_enable.sh"
  import_desktop_environment
  systemctl --user daemon-reload
  if ! systemctl --user restart "$SERVICE_NAME"; then
    show_failure
    fail "LocalSync could not be restarted."
  fi
  if ! wait_for_health; then
    show_failure
    fail "LocalSync did not become healthy at $HEALTH_URL"
  fi
  printf '\n%s\n' "LocalSync restarted successfully and passed its health check."
}

disable_service() {
  require_regular_user
  require_user_systemd
  if systemctl --user is-enabled "$SERVICE_NAME" >/dev/null 2>&1; then
    systemctl --user disable "$SERVICE_NAME" >/dev/null
    printf '%s\n' "LocalSync startup is DISABLED."
  else
    printf '%s\n' "LocalSync startup is already DISABLED."
  fi
  printf '%s\n' "The currently running LocalSync process was not changed."
}

delete_service() {
  require_regular_user
  require_user_systemd
  systemctl --user disable --now "$SERVICE_NAME" >/dev/null 2>&1 || true
  if [[ -f "$UNIT_FILE" ]]; then
    [[ "$UNIT_FILE" == "$SYSTEMD_USER_DIR/$SERVICE_NAME" ]] \
      || fail "Refusing to remove an unexpected service path: $UNIT_FILE"
    rm -f -- "$UNIT_FILE"
    printf '%s\n' "LocalSync systemd registration removed."
  else
    printf '%s\n' "LocalSync systemd registration was not present."
  fi
  systemctl --user daemon-reload
  systemctl --user reset-failed "$SERVICE_NAME" >/dev/null 2>&1 || true
  printf '%s\n' "The project, database, encryption key, groups, settings, and history were preserved."
}

show_status() {
  require_regular_user
  require_user_systemd
  systemctl --user status "$SERVICE_NAME" --no-pager || true
  if [[ -x "$VENV_PYTHON" ]] && health_check_once; then
    printf '\n%s\n' "Health endpoint: OK ($HEALTH_URL)"
  else
    printf '\n%s\n' "Health endpoint: unavailable ($HEALTH_URL)"
  fi
}

usage() {
  printf 'Usage: bash %s {enable|disable|restart|delete|status|check}\n' "$0"
}

case "${1:-}" in
  enable) enable_service ;;
  disable) disable_service ;;
  restart) restart_service ;;
  delete) delete_service ;;
  status) show_status ;;
  check) require_regular_user; preflight ;;
  *) usage; exit 2 ;;
esac
