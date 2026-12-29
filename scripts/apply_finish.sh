#!/bin/bash
# Finish a dashboard-driven apply or rollback after git checkout/reset.
#
# Lightweight upgrade path (not full install.sh): refresh Python deps,
# run idempotent post-update migrations (sudoers, systemd unit, HAL patch
# if needed), then restart the service. Typical runtime: about 1-2 minutes.
# Full install.sh remains for manual SSH upgrades when release notes call
# for it.
set -euo pipefail

MESHPOINT_DIR="${MESHPOINT_DIR:-/opt/meshpoint}"
SERVICE="${MESHPOINT_SERVICE:-meshpoint}"
PYTHON="$MESHPOINT_DIR/venv/bin/python"
CHECK="$MESHPOINT_DIR/scripts/verify_runtime.py"
REQ="${MESHPOINT_DIR}/requirements.txt"

log() {
    echo "[apply_finish] $*"
    logger -t meshpoint-apply-finish "$*" 2>/dev/null || true
}

# A failed migration may leave the old gateway stop hook loaded on a node.
# Never restart from the error path.
trap 'log "failed near line ${LINENO}; automatic restart withheld"' ERR

# Do NOT systemctl stop here. This script is spawned from the meshpoint
# service process; stop kills the unit cgroup and terminates us before
# pip or restart can finish. Restart at the end stops the concentrator.

if [[ ! -x "$PYTHON" || ! -f "$REQ" || ! -f "$CHECK" ]]; then
    log "Missing installed venv or release files. Automatic restart withheld."
    exit 1
fi
log "Refreshing Python dependencies"
"$PYTHON" -IB -m pip install --disable-pip-version-check --no-input -q -r "$REQ" pyserial
"$PYTHON" -IB -m pip check --disable-pip-version-check

# Only move generated siblings after the dependencies resolve. The service
# keeps running until the stock platform migrations have also succeeded.
"$PYTHON" -IB "$CHECK" --quarantine
"$PYTHON" -IB "$CHECK"

log "Running post_update migrations"
/bin/bash "${MESHPOINT_DIR}/scripts/post_update.sh"

log "Restarting ${SERVICE}"
/usr/bin/systemctl restart "${SERVICE}"
trap - ERR
log "Done"
