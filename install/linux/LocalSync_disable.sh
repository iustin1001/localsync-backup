#!/usr/bin/env bash
# Disable future LocalSync startup without stopping the running service.
set -Eeuo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec bash "$SCRIPT_DIR/LocalSync_service.sh" disable "$@"
