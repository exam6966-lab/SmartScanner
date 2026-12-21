#!/usr/bin/env bash
# Renders systemd units and sudoers from the repository templates and migrates config.env.
# Called by install.sh and update.sh (root only). Safe to run repeatedly.
#   --no-config-migrate   leave /etc/smartscanner/config.env untouched (used by rollback)
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: run as root."
  exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CFG_DIR="/etc/smartscanner"
CFG_FILE="${CFG_DIR}/config.env"
MIGRATE=1
[ "${1:-}" = "--no-config-migrate" ] && MIGRATE=0

# Determine the service user: env, existing unit, owner of the data folder, then sudo caller
TARGET_USER="${TARGET_USER:-}"
if [ -z "$TARGET_USER" ] && [ -f /etc/systemd/system/smartscanner.service ]; then
  TARGET_USER="$(sed -n 's/^User=//p' /etc/systemd/system/smartscanner.service | head -n1)"
fi
if [ -z "$TARGET_USER" ] && [ -d "${APP_DIR}/data" ]; then
  TARGET_USER="$(stat -c %U "${APP_DIR}/data")"
fi
TARGET_USER="${TARGET_USER:-${SUDO_USER:-}}"
if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
  echo "ERROR: cannot determine the service user. Run: sudo TARGET_USER=<name> ./install.sh"
  exit 1
fi

mkdir -p "$CFG_DIR"
if [ ! -f "$CFG_FILE" ]; then
  cp "${APP_DIR}/config.env.example" "$CFG_FILE"
  sed -i "s|^DATA_DIR=.*|DATA_DIR=${APP_DIR}/data|" "$CFG_FILE"
fi
chmod 640 "$CFG_FILE"
chown "root:${TARGET_USER}" "$CFG_FILE"

if [ "$MIGRATE" -eq 1 ]; then
  # v1.1: web interface on port 80, version comes from the VERSION file, Motion Wake off by default
  sed -i 's|^PORT=5000$|PORT=80|' "$CFG_FILE"
  sed -i '/^APP_VERSION=/d' "$CFG_FILE"
  grep -q '^PORT=' "$CFG_FILE" || echo "PORT=80" >> "$CFG_FILE"
fi

# sudoers: only the commands the web interface needs
SUDOERS_FILE="/etc/sudoers.d/smartscanner"
cat > "$SUDOERS_FILE" <<EOT
${TARGET_USER} ALL=(root) NOPASSWD: /usr/sbin/shutdown, /usr/sbin/reboot, /usr/bin/systemctl poweroff, /bin/systemctl poweroff, /usr/bin/systemctl reboot, /bin/systemctl reboot, /usr/bin/nmcli, /bin/systemctl restart smartscanner.service, ${APP_DIR}/update.sh
EOT
chmod 440 "$SUDOERS_FILE"
visudo -cf "$SUDOERS_FILE" >/dev/null

chmod +x "${APP_DIR}"/*.sh
sed -e "s|__USER__|${TARGET_USER}|g" -e "s|__APP_DIR__|${APP_DIR}|g" \
  "${APP_DIR}/smartscanner.service" > /etc/systemd/system/smartscanner.service
sed -e "s|__APP_DIR__|${APP_DIR}|g" \
  "${APP_DIR}/smartscanner-hotspot.service" > /etc/systemd/system/smartscanner-hotspot.service

systemctl daemon-reload
systemctl enable smartscanner.service smartscanner-hotspot.service >/dev/null 2>&1
echo "System files applied for user ${TARGET_USER}."
