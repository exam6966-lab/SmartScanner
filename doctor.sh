#!/usr/bin/env bash
# Diagnostic health check for SmartScanner (non-zero exit on critical failure).
set -uo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TARGET_USER="${SUDO_USER:-${USER:-}}"
[ -z "$TARGET_USER" ] || [ "$TARGET_USER" = "root" ] && TARGET_USER="$(stat -c %U "$APP_DIR")"
CFG="/etc/smartscanner/config.env"
PORT="$(sed -n 's/^PORT=//p' "$CFG" 2>/dev/null | head -n1 | tr -d '\r ')"
PORT="${PORT:-80}"
FAIL=0

echo "=== SmartScanner Doctor (v$(cat "${APP_DIR}/VERSION" 2>/dev/null || echo '?')) ==="

echo "[1] systemd service and boot time:"
if systemctl is-active --quiet smartscanner.service; then
  echo "  OK: smartscanner.service is active"
else
  echo "  FAIL: smartscanner.service is NOT active (journalctl -u smartscanner -n 40)"
  FAIL=1
fi
if systemctl is-enabled --quiet smartscanner.service; then
  echo "  OK: enabled at boot"
else
  echo "  FAIL: not enabled at boot (run: sudo ./install.sh)"
  FAIL=1
fi
if grep -q "network-online" /etc/systemd/system/smartscanner.service 2>/dev/null; then
  echo "  FAIL: unit still waits for network-online.target (run: sudo ./install.sh)"
  FAIL=1
fi
ENTER_US="$(systemctl show -p ActiveEnterTimestampMonotonic --value smartscanner.service 2>/dev/null || echo 0)"
if [ "${ENTER_US:-0}" -gt 0 ] 2>/dev/null; then
  READY_S=$((ENTER_US / 1000000))
  if [ "$READY_S" -le 60 ]; then
    echo "  OK: service became active ${READY_S}s after boot (target < 60 s)"
  else
    echo "  WARN: service became active ${READY_S}s after boot (target < 60 s)"
  fi
fi

echo "[2] Web port ${PORT} (no other program may use it):"
LISTENER="$(ss -ltnpH "sport = :${PORT}" 2>/dev/null | head -n1)"
if [ -z "$LISTENER" ]; then
  echo "  WARN: nothing is listening on port ${PORT}"
elif echo "$LISTENER" | grep -q "python"; then
  echo "  OK: $(echo "$LISTENER" | grep -o 'users:.*' | head -c 80)"
else
  echo "  FAIL: port ${PORT} is held by another process: ${LISTENER}"
  FAIL=1
fi
for old in pi-scanner.service piscanner.service; do
  if systemctl is-enabled --quiet "$old" 2>/dev/null || systemctl is-active --quiet "$old" 2>/dev/null; then
    echo "  FAIL: legacy unit ${old} is still enabled/active (run: sudo ./cleanup-legacy.sh)"
    FAIL=1
  fi
done

echo "[3] User groups (video / i2c / netdev):"
GROUPS_OUT="$(id -nG "$TARGET_USER" 2>/dev/null || true)"
if echo " $GROUPS_OUT " | grep -q " video "; then
  echo "  OK: ${TARGET_USER} is in video group"
else
  echo "  FAIL: ${TARGET_USER} is missing video group"
  FAIL=1
fi
if getent group i2c >/dev/null; then
  if echo " $GROUPS_OUT " | grep -q " i2c "; then
    echo "  OK: ${TARGET_USER} is in i2c group"
  else
    echo "  WARN: ${TARGET_USER} is not in i2c group (needed for PiSugar)"
  fi
fi

echo "[4] Python dependencies (venv):"
if "${APP_DIR}/venv/bin/python" -c "import flask, waitress, cv2, numpy, picamera2" 2>/dev/null; then
  echo "  OK: flask, waitress, cv2, numpy, picamera2 import cleanly"
else
  echo "  FAIL: One or more Python dependencies failed to import"
  FAIL=1
fi

echo "[5] Camera detection:"
if command -v rpicam-hello >/dev/null 2>&1; then
  CAM_OUT="$(rpicam-hello --list-cameras 2>&1 || true)"
  if echo "$CAM_OUT" | grep -qi "arducam"; then
    echo "  OK: Arducam sensor detected"
  elif systemctl is-active --quiet smartscanner.service && grep -q "^dtoverlay=arducam-64mp" /boot/firmware/config.txt /boot/config.txt 2>/dev/null; then
    echo "  OK: arducam-64mp configured (sensor currently held by smartscanner.service)"
  else
    echo "  WARN: Verify camera ribbon and dtoverlay=arducam-64mp"
  fi
else
  echo "  WARN: rpicam-hello not found"
fi

echo "[6] Memory, Swap, Disk:"
free -m | awk 'NR==2{printf "  RAM: total=%sMB used=%sMB avail=%sMB\n",$2,$3,$7} NR==3{printf "  Swap: total=%sMB used=%sMB\n",$2,$3}'
df -h / | awk 'NR==2{printf "  Disk: total=%s used=%s avail=%s (%s)\n",$2,$3,$4,$5}'

echo "[7] Temperature & Voltage:"
if command -v vcgencmd >/dev/null 2>&1; then
  echo "  Temp: $(vcgencmd measure_temp)"
  THR="$(vcgencmd get_throttled)"
  echo "  Throttled: ${THR}"
  if [ "$THR" != "throttled=0x0" ]; then
    echo "  WARN: Power or thermal event flag present"
  fi
fi

echo "[8] Network & Tailscale:"
echo "  Hostname: $(hostname) (expected smartscanner for http://smartscanner.local)"
echo "  Local IP: $(hostname -I | awk '{print $1}')"
if command -v tailscale >/dev/null 2>&1; then
  echo "  Tailscale IP: $(tailscale ip -4 2>/dev/null || echo 'not connected')"
else
  echo "  WARN: tailscale not installed"
fi

echo "[9] PiSugar battery:"
if command -v i2cdetect >/dev/null 2>&1; then
  I2C_OUT="$(i2cdetect -y 1 2>/dev/null || true)"
  if echo "$I2C_OUT" | grep -qE "(^| )75( |$)"; then
    echo "  OK: PiSugar 2 / 2 Pro chip detected at 0x75"
  elif echo "$I2C_OUT" | grep -qE "(^| )57( |$)"; then
    echo "  OK: PiSugar 3 detected at 0x57"
  else
    echo "  INFO: No PiSugar on I2C bus 1 (AC-only mode). Output of: i2cdetect -y 1"
    echo "$I2C_OUT" | sed 's/^/    /'
  fi
else
  echo "  WARN: i2c-tools not installed"
fi
if systemctl is-active --quiet pisugar-server 2>/dev/null; then
  echo "  OK: pisugar-server is running"
else
  echo "  INFO: pisugar-server not running (battery readings need it for PiSugar 2: INSTALL_PISUGAR=1 sudo ./install.sh)"
fi

echo "[10] Power controls (sudo shutdown / reboot):"
if [ "$(id -u)" -eq 0 ]; then
  RUN_AS=(sudo -u "$TARGET_USER")
else
  RUN_AS=()
fi
if "${RUN_AS[@]}" sudo -n -l /usr/sbin/shutdown -h now >/dev/null 2>&1; then
  echo "  OK: ${TARGET_USER} may run 'sudo -n shutdown' without a password"
else
  echo "  FAIL: sudo shutdown is not permitted for ${TARGET_USER} (run: sudo ./install.sh)"
  FAIL=1
fi
if grep -q "^dtoverlay=gpio-shutdown" /boot/firmware/config.txt /boot/config.txt 2>/dev/null; then
  echo "  OK: physical shutdown button overlay enabled (gpio-shutdown)"
else
  echo "  INFO: no physical shutdown button configured (optional, see docs/HARDWARE.md)"
fi

echo "[11] Video recording (ffmpeg and hardware H.264 encoder):"
if command -v ffmpeg >/dev/null 2>&1; then
  echo "  OK: ffmpeg installed ($(ffmpeg -version 2>/dev/null | head -n1 | cut -d' ' -f1-3))"
else
  echo "  FAIL: ffmpeg is missing, recording cannot start (run: sudo apt install -y ffmpeg)"
  FAIL=1
fi
if ls /dev/video1[0-9] >/dev/null 2>&1; then
  echo "  OK: V4L2 codec devices present (hardware H.264 encoder)"
else
  echo "  WARN: no /dev/video1x codec device found (hardware H.264 encoder unavailable)"
fi
VID_DIR="${APP_DIR}/data/videos"
[ -d "$VID_DIR" ] && echo "  INFO: $(ls "$VID_DIR" 2>/dev/null | wc -l) video file(s), $(du -sh "$VID_DIR" 2>/dev/null | cut -f1) used"

echo "[12] English-only repository check (code, config, docs):"
python3 - "$APP_DIR" <<'PYEOF'
import os, re, sys
root = sys.argv[1]
arabic = re.compile("[\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
skip_dirs = {".git", "venv", ".venv", "data", "__pycache__", "backup-rename"}
skip_files = {"work_document.md"}  # the Arabic project document is the one allowed exception
bad = []
for d, dirs, files in os.walk(root):
    dirs[:] = [x for x in dirs if x not in skip_dirs]
    for f in files:
        if f in skip_files or f.endswith((".jpg", ".png", ".db", ".pyc")):
            continue
        path = os.path.join(d, f)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                for n, line in enumerate(fh, 1):
                    if arabic.search(line):
                        bad.append(f"{os.path.relpath(path, root)}:{n}")
                        break
        except (UnicodeDecodeError, OSError):
            continue
if bad:
    print("  FAIL: Arabic text found in: " + ", ".join(bad))
    sys.exit(1)
print("  OK: no Arabic characters in code, config or docs")
PYEOF
[ $? -ne 0 ] && FAIL=1

exit "$FAIL"
