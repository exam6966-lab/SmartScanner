#!/usr/bin/env bash
# Single-step installer for SmartScanner on Raspberry Pi OS Lite (Bookworm).
# Optional environment switches:
#   INSTALL_PISUGAR=1   also run the official PiSugar power-manager installer (interactive)
#   SET_HOSTNAME=0      do not rename the device to LOCAL_HOSTNAME (default: rename to smartscanner)
set -euo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "ERROR: Please run with sudo: sudo ./install.sh"
  exit 1
fi

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${TARGET_USER:-${SUDO_USER:-}}"
if [ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ]; then
  TARGET_USER="$(stat -c %U "$APP_DIR")"
fi
export TARGET_USER
SERVICE_NAME="smartscanner.service"
WANT_HOSTNAME="${LOCAL_HOSTNAME:-smartscanner}"

echo "=== SmartScanner Installer ==="
echo "App directory: ${APP_DIR}"
echo "Service user : ${TARGET_USER}"

echo "[1/8] Checking system packages..."
apt-get update -y
apt-get install -y --no-install-recommends \
  python3-venv python3-pip python3-opencv python3-numpy python3-picamera2 \
  network-manager i2c-tools git curl avahi-daemon ffmpeg

echo "[2/8] Checking user groups (video, i2c, netdev)..."
for grp in video i2c netdev; do
  if getent group "$grp" >/dev/null; then
    usermod -aG "$grp" "$TARGET_USER" || true
  fi
done

echo "[3/8] Cleaning up the old Pi Scanner project (archived, not deleted)..."
"${APP_DIR}/cleanup-legacy.sh" || echo "  WARN: legacy cleanup reported a problem (continuing)."

echo "[4/8] Creating Python virtual environment (--system-site-packages)..."
if [ ! -d "${APP_DIR}/venv" ]; then
  sudo -u "$TARGET_USER" python3 -m venv --system-site-packages "${APP_DIR}/venv"
fi
sudo -u "$TARGET_USER" "${APP_DIR}/venv/bin/pip" install --upgrade pip >/dev/null 2>&1 || true
sudo -u "$TARGET_USER" "${APP_DIR}/venv/bin/pip" install -r "${APP_DIR}/requirements.txt"

echo "[5/8] Preparing data folders, config, sudo permissions and systemd units..."
mkdir -p "${APP_DIR}/data/scans" "${APP_DIR}/data/thumbs"
chown -R "${TARGET_USER}:${TARGET_USER}" "${APP_DIR}/data"
"${APP_DIR}/apply-system-files.sh"

echo "[6/8] Device name (${WANT_HOSTNAME}.local)..."
if [ "${SET_HOSTNAME:-1}" = "1" ] && [ "$(hostname)" != "$WANT_HOSTNAME" ]; then
  OLD_HOST="$(hostname)"
  hostnamectl set-hostname "$WANT_HOSTNAME" || true
  if grep -q "^127.0.1.1" /etc/hosts; then
    sed -i "s/^127.0.1.1.*/127.0.1.1\t${WANT_HOSTNAME}/" /etc/hosts
  else
    echo -e "127.0.1.1\t${WANT_HOSTNAME}" >> /etc/hosts
  fi
  echo "  renamed ${OLD_HOST} -> ${WANT_HOSTNAME}"
  systemctl restart avahi-daemon >/dev/null 2>&1 || true
fi

echo "[7/8] PiSugar battery support..."
if [ "${INSTALL_PISUGAR:-0}" = "1" ]; then
  echo "  Downloading the official PiSugar installer (choose your model when asked)."
  curl -fsSL http://cdn.pisugar.com/release/pisugar-power-manager.sh -o /tmp/pisugar-power-manager.sh
  bash /tmp/pisugar-power-manager.sh -c release || echo "  WARN: PiSugar installer failed; see docs/HARDWARE.md"
else
  echo "  Skipped. Re-run with INSTALL_PISUGAR=1 to install pisugar-server (see docs/HARDWARE.md)."
fi

echo "[8/8] Starting SmartScanner service..."
systemctl restart "$SERVICE_NAME"
sleep 4
systemctl is-active --quiet "$SERVICE_NAME" && echo "OK: ${SERVICE_NAME} is running!" || echo "WARN: Check logs with: journalctl -u ${SERVICE_NAME} -n 40"

echo ""
echo "Installation complete!"
echo "Open: http://${WANT_HOSTNAME}.local   (or http://$(hostname -I | awk '{print $1}'))"
echo "Default login: admin / admin  (change password immediately on first login)"
echo "Run diagnostics: sudo ./doctor.sh"
