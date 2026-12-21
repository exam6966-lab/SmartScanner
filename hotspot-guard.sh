#!/usr/bin/env bash
# Automatic Wi-Fi hotspot fallback if no known Wi-Fi connects after boot.
set -euo pipefail

HOTSPOT_SSID="${HOTSPOT_SSID:-SmartScanner-Setup}"
HOTSPOT_PASS="${HOTSPOT_PASS:-}"
WAIT_SEC="${HOTSPOT_BOOT_WAIT_SEC:-75}"

if ! command -v nmcli >/dev/null 2>&1; then
  exit 0
fi

elapsed=0
while [ "$elapsed" -lt "$WAIT_SEC" ]; do
  state="$(nmcli -t -f DEVICE,STATE dev status 2>/dev/null | awk -F: '$1=="wlan0"{print $2}' || true)"
  if [ "$state" = "connected" ]; then
    exit 0
  fi
  sleep 5
  elapsed=$((elapsed + 5))
done

# Still disconnected -> launch setup hotspot
nmcli connection delete "$HOTSPOT_SSID" >/dev/null 2>&1 || true
if [ -n "$HOTSPOT_PASS" ] && [ "${#HOTSPOT_PASS}" -ge 8 ]; then
  nmcli device wifi hotspot ifname wlan0 con-name "$HOTSPOT_SSID" ssid "$HOTSPOT_SSID" password "$HOTSPOT_PASS"
else
  nmcli device wifi hotspot ifname wlan0 con-name "$HOTSPOT_SSID" ssid "$HOTSPOT_SSID"
fi
