#!/usr/bin/env bash
# Validate and restart the LocalSync systemd user service.
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec bash "$SCRIPT_DIR/LocalSync_service.sh" restart "$@"
