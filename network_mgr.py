"""Wi-Fi management, safe Hotspot fallback, and Tailscale status via nmcli."""

import json
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional

import config


def _run(cmd: List[str], timeout: int = 15) -> tuple:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return (proc.returncode, proc.stdout.strip(), proc.stderr.strip())
    except Exception as exc:
        return (1, "", str(exc))


def _nmcli_prefix() -> List[str]:
    if shutil.which("sudo"):
        return ["sudo", "-n", "nmcli"]
    return ["nmcli"]


def get_local_ip() -> Optional[str]:
    rc, out, _ = _run(["hostname", "-I"], timeout=3)
    if rc == 0 and out:
        for ip in out.split():
            if not ip.startswith("100.") and ":" not in ip:
                return ip
    return None


def get_active_wifi() -> Dict[str, Any]:
    if not shutil.which("nmcli"):
        return {"available": False, "ssid": None, "hotspot_active": False}
    rc, out, _ = _run(
        ["nmcli", "-t", "-f", "ACTIVE,SSID,DEVICE,SIGNAL", "dev", "wifi", "list"],
        timeout=8,
    )
    ssid = None
    signal = None
    if rc == 0:
        for line in out.splitlines():
            parts = line.split(":")
            if len(parts) >= 4 and parts[0] == "yes":
                ssid = parts[1]
                signal = int(parts[3]) if parts[3].isdigit() else None
                break

    rc2, active_conns, _ = _run(
        ["nmcli", "-t", "-f", "NAME,TYPE,DEVICE", "connection", "show", "--active"],
        timeout=5,
    )
    hotspot_active = False
    active_conn_name = None
    if rc2 == 0:
        for line in active_conns.splitlines():
            parts = line.split(":")
            if len(parts) >= 3 and parts[2] == "wlan0":
                active_conn_name = parts[0]
                if parts[0] == config.HOTSPOT_SSID:
                    hotspot_active = True
                break

    return {
        "available": True,
        "ssid": config.HOTSPOT_SSID if hotspot_active else ssid,
        "signal": signal,
        "hotspot_active": hotspot_active,
        "connection_name": active_conn_name,
    }


def get_tailscale_status() -> Dict[str, Any]:
    if not shutil.which("tailscale"):
        return {"installed": False, "connected": False, "ip": None, "dns_name": None}
    rc, out, _ = _run(["tailscale", "status", "--json"], timeout=5)
    if rc != 0 or not out:
        return {"installed": True, "connected": False, "ip": None, "dns_name": None}
    try:
        data = json.loads(out)
        backend_state = data.get("BackendState", "")
        self_info = data.get("Self", {})
        ips = self_info.get("TailscaleIPs") or []
        ipv4 = next((ip for ip in ips if "." in ip), None)
        dns_name = (self_info.get("DNSName") or "").rstrip(".") or None
        return {
            "installed": True,
            "connected": backend_state == "Running" and bool(ipv4),
            "state": backend_state,
            "ip": ipv4,
            "dns_name": dns_name,
        }
    except Exception:
        return {"installed": True, "connected": False, "ip": None, "dns_name": None}


def _local_url() -> str:
    suffix = "" if config.PORT == 80 else f":{config.PORT}"
    return f"http://{config.LOCAL_HOSTNAME}.local{suffix}"


def get_network_status() -> Dict[str, Any]:
    wifi = get_active_wifi()
    return {
        "local_ip": get_local_ip(),
        "local_url": _local_url(),
        "wifi": wifi,
        "tailscale": get_tailscale_status(),
        "hotspot_ssid": config.HOTSPOT_SSID,
    }


def scan_wifi_networks() -> List[Dict[str, Any]]:
    if not shutil.which("nmcli"):
        raise RuntimeError("NetworkManager (nmcli) is not available.")
    _run(["nmcli", "dev", "wifi", "rescan"], timeout=10)
    rc, out, err = _run(
        ["nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY,ACTIVE", "dev", "wifi", "list"],
        timeout=10,
    )
    if rc != 0:
        raise RuntimeError(err or "Failed to scan Wi-Fi networks.")
    seen: Dict[str, Dict[str, Any]] = {}
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) < 4:
            continue
        ssid = parts[0].strip()
        if not ssid:
            continue
        sig = int(parts[1]) if parts[1].isdigit() else 0
        sec = parts[2].strip() or "Open"
        active = parts[3] == "yes"
        if ssid not in seen or sig > seen[ssid]["signal"] or active:
            seen[ssid] = {
                "ssid": ssid,
                "signal": sig,
                "security": sec,
                "active": active,
            }
    return sorted(seen.values(), key=lambda x: (not x["active"], -x["signal"]))


def start_hotspot() -> Dict[str, Any]:
    if not shutil.which("nmcli"):
        raise RuntimeError("NetworkManager (nmcli) is not available.")
    nm = _nmcli_prefix()
    # Remove any stale hotspot profile first so settings stay clean
    _run(nm + ["connection", "delete", config.HOTSPOT_SSID], timeout=8)
    cmd = nm + [
        "device",
        "wifi",
        "hotspot",
        "ifname",
        "wlan0",
        "con-name",
        config.HOTSPOT_SSID,
        "ssid",
        config.HOTSPOT_SSID,
    ]
    if config.HOTSPOT_PASS and len(config.HOTSPOT_PASS) >= 8:
        cmd += ["password", config.HOTSPOT_PASS]
    rc, out, err = _run(cmd, timeout=20)
    if rc != 0:
        raise RuntimeError(err or out or "Failed to start setup hotspot.")
    return {
        "ok": True,
        "ssid": config.HOTSPOT_SSID,
        "ip": "10.42.0.1",
        "message": f"Hotspot '{config.HOTSPOT_SSID}' is active.",
    }


def connect_wifi(ssid: str, password: str) -> Dict[str, Any]:
    """Connect to a Wi-Fi network with automatic rollback to previous network or hotspot."""
    ssid = (ssid or "").strip()
    if not ssid:
        raise ValueError("Wi-Fi network name (SSID) is required.")
    if not shutil.which("nmcli"):
        raise RuntimeError("NetworkManager (nmcli) is not available.")

    nm = _nmcli_prefix()
    previous = get_active_wifi().get("connection_name")

    cmd = nm + ["device", "wifi", "connect", ssid, "ifname", "wlan0"]
    if password:
        cmd += ["password", password]

    rc, out, err = _run(cmd, timeout=config.WIFI_CONNECT_TIMEOUT_SEC)
    if rc == 0:
        time.sleep(2)
        new_ip = get_local_ip()
        return {
            "ok": True,
            "ssid": ssid,
            "ip": new_ip,
            "message": f"Connected to '{ssid}'.",
        }

    # Connection failed (e.g. wrong password) -> safe rollback!
    if previous and previous != config.HOTSPOT_SSID:
        r_rc, _, _ = _run(nm + ["connection", "up", previous], timeout=15)
        if r_rc == 0:
            raise RuntimeError(
                f"Failed to connect to '{ssid}' ({err or out}). "
                f"Automatically restored previous network '{previous}'."
            )

    try:
        start_hotspot()
        raise RuntimeError(
            f"Failed to connect to '{ssid}' ({err or out}). "
            f"Setup hotspot '{config.HOTSPOT_SSID}' started automatically."
        )
    except Exception:
        raise RuntimeError(f"Failed to connect to '{ssid}': {err or out}")
