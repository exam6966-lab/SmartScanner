#!/usr/bin/env bash
# Safe updater for SmartScanner: config + database backup, health check, automatic rollback.
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: Please run with sudo: sudo ./update.sh [--ref <tag>] [-y]"
  exit 1
fi

# Stage 1: re-run from a temporary copy ("git checkout" rewrites this very file while bash reads it).
# When started by the web service (no terminal) the copy runs as a separate systemd unit, so
# restarting smartscanner.service cannot kill the update midway.
if [ -z "${SMARTSCANNER_UPDATE_COPY:-}" ]; then
  SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  TMP_COPY="$(mktemp /tmp/smartscanner-update.XXXXXX.sh)"
  cp "${BASH_SOURCE[0]}" "$TMP_COPY"
  chmod 700 "$TMP_COPY"
  if [ ! -t 1 ] && command -v systemd-run >/dev/null 2>&1; then
    echo "Update started in the background. Log: /var/log/smartscanner-update.log"
    exec systemd-run --quiet --collect --unit "smartscanner-update-$$" \
      --setenv=SMARTSCANNER_UPDATE_COPY=1 --setenv=SMARTSCANNER_APP_DIR="$SRC_DIR" \
      bash "$TMP_COPY" "$@"
  fi
  export SMARTSCANNER_UPDATE_COPY=1 SMARTSCANNER_APP_DIR="$SRC_DIR"
  exec bash "$TMP_COPY" "$@"
fi

# Stage 2: log to a file when there is no terminal
if [ ! -t 1 ]; then
  exec >>/var/log/smartscanner-update.log 2>&1
  echo "=== update $(date -Is) ==="
fi

APP_DIR="$SMARTSCANNER_APP_DIR"
CFG_DIR="/etc/smartscanner"
SERVICE_NAME="smartscanner.service"
REF=""
AUTO_YES=0

while [ $# -gt 0 ]; do
  case "$1" in
    --ref) REF="$2"; shift 2 ;;
    -y|--yes) AUTO_YES=1; shift ;;
    *) echo "Unknown option: $1"; exit 1 ;;
  esac
done

if [ ! -d "${APP_DIR}/.git" ]; then
  echo "ERROR: ${APP_DIR} is not a git repository."
  exit 1
fi

cd "$APP_DIR"
PREV_COMMIT="$(git rev-parse HEAD)"
PREV_VERSION="$(cat VERSION 2>/dev/null || echo unknown)"
BACKUP_DIR="/tmp/smartscanner-backup-$(date +%Y%m%d-%H%M%S)"
mkdir -p "$BACKUP_DIR"
cp -a "${CFG_DIR}/config.env" "${BACKUP_DIR}/" 2>/dev/null || true
cp -a "${APP_DIR}/data/smartscanner.db" "${BACKUP_DIR}/" 2>/dev/null || true

service_port() {
  local p
  p="$(sed -n 's/^PORT=//p' "${CFG_DIR}/config.env" 2>/dev/null | head -n1 | tr -d '\r ')"
  echo "${p:-80}"
}

wait_healthy() {
  # Up to 45 s for the web interface to answer (login page is public)
  local port i
  port="$(service_port)"
  for i in $(seq 1 15); do
    if systemctl is-active --quiet "$SERVICE_NAME" && \
       curl -fs -o /dev/null --max-time 3 "http://127.0.0.1:${port}/login"; then
      return 0
    fi
    sleep 3
  done
  return 1
}

rollback() {
  trap - ERR
  echo "UPDATE FAILED -> Rolling back to ${PREV_VERSION} (${PREV_COMMIT})..."
  git checkout -f "$PREV_COMMIT" >/dev/null 2>&1 || git reset --hard "$PREV_COMMIT" >/dev/null 2>&1 || true
  [ -f "${BACKUP_DIR}/config.env" ] && cp -a "${BACKUP_DIR}/config.env" "${CFG_DIR}/config.env"
  if [ -f "${BACKUP_DIR}/smartscanner.db" ]; then
    rm -f "${APP_DIR}/data/smartscanner.db-wal" "${APP_DIR}/data/smartscanner.db-shm"
    cp -a "${BACKUP_DIR}/smartscanner.db" "${APP_DIR}/data/smartscanner.db"
    chown --reference="${APP_DIR}/data" "${APP_DIR}/data/smartscanner.db" 2>/dev/null || true
  fi
  # Re-render the previous release's unit files without touching the restored config
  "${APP_DIR}/apply-system-files.sh" --no-config-migrate >/dev/null 2>&1 || true
  # Undo image renames made by a newer release, if any
  sudo -u "$(stat -c %U "${APP_DIR}/data")" "${APP_DIR}/venv/bin/python" "${APP_DIR}/migrate_names.py" --rollback >/dev/null 2>&1 || true
  systemctl daemon-reload
  systemctl restart "$SERVICE_NAME" || true
  echo "Rollback complete."
  exit 1
}

echo "Fetching updates from origin..."
git fetch --tags origin

if [ -n "$REF" ]; then
  TARGET="$REF"
else
  TARGET="origin/main"
fi

echo "Changes to apply:"
git log --oneline "${PREV_COMMIT}..${TARGET}" || true

if [ "$AUTO_YES" -ne 1 ]; then
  read -r -p "Apply update now? [y/N]: " ans
  if [ "$ans" != "y" ] && [ "$ans" != "Y" ]; then
    echo "Aborted."
    exit 0
  fi
fi

trap rollback ERR
git checkout -f "$TARGET"
"${APP_DIR}/venv/bin/pip" install -q -r "${APP_DIR}/requirements.txt"
if [ -x "${APP_DIR}/apply-system-files.sh" ]; then
  "${APP_DIR}/apply-system-files.sh"
else
  systemctl daemon-reload
fi
systemctl restart "$SERVICE_NAME"

if ! wait_healthy; then
  rollback
fi

trap - ERR
echo "OK: SmartScanner updated to $(cat VERSION 2>/dev/null || echo '?') (was ${PREV_VERSION})."
rm -rf "$BACKUP_DIR" "${SMARTSCANNER_UPDATE_COPY:+$0}"
