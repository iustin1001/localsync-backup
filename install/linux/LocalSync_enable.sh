#!/usr/bin/env bash
# Enable and immediately start the LocalSync systemd user service.
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec bash "$SCRIPT_DIR/LocalSync_service.sh" enable "$@"
