#!/usr/bin/env bash
# Disable and archive anything left over from the old Pi Scanner project.
# Nothing is deleted: units and folders are moved to ~/old-backup/ for the service user.
set -uo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: run with sudo: sudo ./cleanup-legacy.sh"
  exit 1
fi

TARGET_USER="${TARGET_USER:-${SUDO_USER:-}}"
if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
  echo "ERROR: set TARGET_USER (the normal account that owns the project)."
  exit 1
fi
HOME_DIR="$(getent passwd "$TARGET_USER" | cut -d: -f6)"
BACKUP="${HOME_DIR}/old-backup"
mkdir -p "$BACKUP"
chown "$TARGET_USER:$TARGET_USER" "$BACKUP"
STAMP="$(date +%Y%m%d-%H%M%S)"

echo "[legacy 1/3] Legacy systemd units"
for unit in pi-scanner.service piscanner.service pi_scanner.service; do
  if systemctl list-unit-files "$unit" 2>/dev/null | grep -q "$unit"; then
    echo "  disabling $unit"
    systemctl disable --now "$unit" >/dev/null 2>&1 || true
    for f in "/etc/systemd/system/$unit" "/lib/systemd/system/$unit"; do
      if [ -f "$f" ]; then
        cp -a "$f" "${BACKUP}/${unit}.${STAMP}.bak"
        rm -f "$f"
      fi
    done
  fi
done
systemctl daemon-reload

echo "[legacy 2/3] Legacy project folders -> ${BACKUP}"
for d in pi-scanner pi-scanner-old-* old-local PiScanner; do
  for path in "${HOME_DIR}"/$d; do
    if [ -d "$path" ]; then
      echo "  moving $path"
      mv "$path" "${BACKUP}/$(basename "$path").${STAMP}"
    fi
  done
done
chown -R "$TARGET_USER:$TARGET_USER" "$BACKUP" 2>/dev/null || true

echo "[legacy 3/3] cron / rc.local references"
if crontab -u "$TARGET_USER" -l 2>/dev/null | grep -qi "pi-scanner\|piscanner"; then
  echo "  WARN: user crontab still mentions the old project. Edit it with: crontab -e"
fi
if [ -f /etc/rc.local ] && grep -qi "pi-scanner\|piscanner" /etc/rc.local; then
  echo "  WARN: /etc/rc.local still mentions the old project. Remove that line manually."
fi
echo "Legacy cleanup done."
