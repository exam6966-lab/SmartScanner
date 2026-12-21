"""Cached system telemetry and centralized PiSugar 2 battery poller."""

import logging
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections import deque
from typing import Any, Dict, Optional, Set, Tuple

import config

_sys_lock = threading.Lock()
_sys_cache: Dict[str, Any] = {}
_sys_cache_ts: float = 0.0
_prev_cpu_totals: Optional[tuple] = None

log = logging.getLogger("smartscanner.health")

bat_i2c_lock = threading.Lock()  # serialises access to the PiSugar socket / I2C bus
_bat_cache_lock = threading.Lock()  # protects the cached snapshot only


def _empty_battery(state: str = "ac_only", message: str = "Direct AC power (no battery module detected)") -> Dict[str, Any]:
    return {
        "available": False,
        "state": state,  # charging | full | on_battery | ac_only | unavailable
        "level": None,  # good | medium | low | critical
        "source": "none",
        "model": None,
        "percentage": None,
        "plugged": None,
        "charging": None,
        "eta_charge_minutes": None,
        "remaining_minutes": None,
        "estimate_kind": None,  # measured | model
        "stale": False,
        "updated_at": time.time(),
        "message": message,
        "capacity_mah": config.BATTERY_CAPACITY_MAH,
    }


_bat_cache: Dict[str, Any] = _empty_battery()
_bat_history: list = []  # (timestamp, smoothed percentage, charging)
_bat_pct_window: deque = deque(maxlen=5)
_bat_last_dir: Optional[bool] = None
_bat_fail_count = 0
_poller_started = False
_i2c_probe_cache: Tuple[float, Set[str]] = (0.0, set())


def get_cpu_temp_c() -> Optional[float]:
    try:
        raw = open("/sys/class/thermal/thermal_zone0/temp", "r", encoding="utf-8").read().strip()
        return round(int(raw) / 1000.0, 1)
    except OSError:
        return None


def get_throttled() -> Dict[str, Any]:
    raw = "0x0"
    try:
        out = subprocess.check_output(
            ["vcgencmd", "get_throttled"], text=True, timeout=2
        ).strip()
        if "=" in out:
            raw = out.split("=", 1)[1].strip()
    except Exception:
        return {
            "raw": "unknown",
            "under_voltage_now": False,
            "throttled_now": False,
            "under_voltage_ever": False,
            "throttled_ever": False,
        }

    try:
        val = int(raw, 16)
    except ValueError:
        val = 0

    return {
        "raw": raw,
        "under_voltage_now": bool(val & 0x1),
        "freq_capped_now": bool(val & 0x2),
        "throttled_now": bool(val & 0x4),
        "soft_temp_now": bool(val & 0x8),
        "under_voltage_ever": bool(val & 0x10000),
        "throttled_ever": bool(val & 0x40000),
    }


def get_mem_info_mb() -> Dict[str, int]:
    info: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    key = parts[0].rstrip(":")
                    if key in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                        info[key] = int(parts[1]) // 1024
    except OSError:
        pass
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", 0)
    swap_total = info.get("SwapTotal", 0)
    swap_free = info.get("SwapFree", 0)
    return {
        "total_mb": total,
        "available_mb": avail,
        "used_mb": max(0, total - avail),
        "swap_total_mb": swap_total,
        "swap_used_mb": max(0, swap_total - swap_free),
    }


def get_mem_available_mb() -> int:
    return get_mem_info_mb().get("available_mb", 0)


def _get_cpu_percent() -> float:
    global _prev_cpu_totals
    try:
        with open("/proc/stat", "r", encoding="utf-8") as f:
            fields = f.readline().split()[1:]
        nums = [int(x) for x in fields[:8]]
        idle = nums[3] + nums[4]
        total = sum(nums)
        if _prev_cpu_totals is None:
            _prev_cpu_totals = (total, idle)
            return 0.0
        dt = total - _prev_cpu_totals[0]
        di = idle - _prev_cpu_totals[1]
        _prev_cpu_totals = (total, idle)
        if dt <= 0:
            return 0.0
        return round((1.0 - (di / dt)) * 100.0, 1)
    except Exception:
        return 0.0


def get_disk_status() -> Dict[str, Any]:
    target = str(config.DATA_DIR) if config.DATA_DIR.exists() else "/"
    usage = shutil.disk_usage(target)
    total_gb = usage.total / (1024 ** 3)
    used_gb = usage.used / (1024 ** 3)
    free_gb = usage.free / (1024 ** 3)
    used_pct = (usage.used / usage.total * 100.0) if usage.total else 0.0

    if used_pct >= config.STORAGE_CRIT_PCT or free_gb < config.STORAGE_MIN_FREE_GB:
        level = "critical"
    elif used_pct >= config.STORAGE_WARN_PCT:
        level = "warn"
    else:
        level = "ok"

    return {
        "total_gb": round(total_gb, 1),
        "used_gb": round(used_gb, 1),
        "free_gb": round(free_gb, 1),
        "used_pct": round(used_pct, 1),
        "level": level,
        "can_save": level != "critical",
    }


def get_uptime_sec() -> int:
    try:
        raw = open("/proc/uptime", "r", encoding="utf-8").read().split()[0]
        return int(float(raw))
    except Exception:
        return 0


def is_time_synced() -> bool:
    if os.path.exists("/run/systemd/timesync/synchronized"):
        return True
    try:
        out = subprocess.check_output(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            text=True,
            timeout=2,
        ).strip().lower()
        return out == "yes"
    except Exception:
        return False


def get_system_snapshot(force: bool = False) -> Dict[str, Any]:
    global _sys_cache, _sys_cache_ts
    now = time.time()
    with _sys_lock:
        if not force and _sys_cache and (now - _sys_cache_ts) < 5.0:
            snap = dict(_sys_cache)
            snap["battery"] = get_battery_snapshot()
            return snap

        temp_c = get_cpu_temp_c()
        throttled = get_throttled()
        mem = get_mem_info_mb()
        disk = get_disk_status()
        cpu_pct = _get_cpu_percent()
        uptime_sec = get_uptime_sec()
        time_synced = is_time_synced()

        if temp_c is None:
            thermal_level = "unknown"
        elif temp_c >= config.TEMP_CRIT_C:
            thermal_level = "critical"
        elif temp_c >= config.TEMP_WARN_C:
            thermal_level = "warn"
        else:
            thermal_level = "ok"

        _sys_cache = {
            "temp_c": temp_c,
            "thermal_level": thermal_level,
            "throttled": throttled,
            "cpu_pct": cpu_pct,
            "mem": mem,
            "disk": disk,
            "uptime_sec": uptime_sec,
            "time_synced": time_synced,
        }
        _sys_cache_ts = now
        snap = dict(_sys_cache)
        snap["battery"] = get_battery_snapshot()
        return snap


# ---- PiSugar centralized poller (PiSugar 2 / 2 Pro via pisugar-server, PiSugar 3 also via I2C) ----

def _pisugar_socket_query(cmd: str) -> Optional[str]:
    try:
        with socket.create_connection((config.PISUGAR_HOST, config.PISUGAR_PORT), timeout=1.5) as sock:
            sock.sendall((cmd + "\n").encode("ascii"))
            data = sock.recv(256).decode("utf-8", errors="ignore").strip()
            if ":" in data:
                return data.split(":", 1)[1].strip()
            return data or None
    except OSError:
        return None


def _probe_i2c_addrs() -> Set[str]:
    """Addresses visible on the I2C bus (cached for 60 s). Empty when i2c-tools or the bus is missing."""
    global _i2c_probe_cache
    ts, cached = _i2c_probe_cache
    if time.time() - ts < 60:
        return cached
    found: Set[str] = set()
    if shutil.which("i2cdetect"):
        try:
            out = subprocess.check_output(
                ["i2cdetect", "-y", str(config.PISUGAR_I2C_BUS)],
                text=True,
                timeout=4,
                stderr=subprocess.DEVNULL,
            )
            for line in out.splitlines()[1:]:
                if ":" not in line:
                    continue
                for tok in line.split(":", 1)[1].split():
                    if re.fullmatch(r"[0-9a-f]{2}", tok):
                        found.add("0x" + tok.lower())
        except Exception:
            pass
    _i2c_probe_cache = (time.time(), found)
    return found


def _detected_pisugar_addr() -> Optional[str]:
    present = _probe_i2c_addrs()
    for addr in config.PISUGAR_PROBE_ADDRS:
        norm = "0x" + addr.lower().replace("0x", "").zfill(2)
        if norm in present:
            return norm
    return None


def _level_for(pct: float) -> str:
    if pct <= config.BATTERY_CRIT_PCT:
        return "critical"
    if pct <= config.BATTERY_LOW_PCT:
        return "low"
    if pct <= 50:
        return "medium"
    return "good"


def _measured_eta(pct: float, charging: bool) -> Tuple[Optional[int], Optional[int]]:
    """Estimate from the observed percentage trend over the last 20 minutes."""
    now = time.time()
    _bat_history.append((now, pct, charging))
    cutoff = now - 1200
    while _bat_history and _bat_history[0][0] < cutoff:
        _bat_history.pop(0)
    same = [(t, p) for (t, p, c) in _bat_history if c == charging]
    if len(same) < 2:
        return (None, None)
    dt_min = (same[-1][0] - same[0][0]) / 60.0
    dp = same[-1][1] - same[0][1]
    if dt_min < 3.0 or abs(dp) < 1.0:
        return (None, None)
    rate_per_min = dp / dt_min
    if charging and rate_per_min > 0.02:
        return (int(max(0, round((100.0 - pct) / rate_per_min))), None)
    if not charging and rate_per_min < -0.02:
        return (None, int(max(0, round(pct / abs(rate_per_min)))))
    return (None, None)


def _model_eta(pct: float, charging: bool, current_a: Optional[float]) -> Tuple[Optional[int], Optional[int]]:
    """Rough estimate from battery capacity and (measured or assumed) current draw."""
    cap = float(config.BATTERY_CAPACITY_MAH)
    if cap <= 0:
        return (None, None)
    if charging:
        ma = abs(current_a) * 1000.0 if current_a else 1000.0
        ma = max(200.0, ma)
        return (int(round((100.0 - pct) / 100.0 * cap / ma * 60.0 * 1.15)), None)
    ma = abs(current_a) * 1000.0 if current_a else float(config.BATTERY_EST_DRAW_MA)
    ma = max(80.0, ma)
    return (None, int(round(pct / 100.0 * cap / ma * 60.0 * 0.9)))


def _build_reading(source: str, model: Optional[str], pct_raw: float, plugged: Optional[bool],
                   charging: Optional[bool], current_a: Optional[float], message: str) -> Dict[str, Any]:
    global _bat_last_dir
    pct_raw = max(0.0, min(100.0, pct_raw))
    direction = bool(charging)
    if _bat_last_dir is not None and direction != _bat_last_dir:
        _bat_pct_window.clear()  # charge direction changed: old samples would skew the average
        _bat_history.clear()
    _bat_last_dir = direction
    _bat_pct_window.append(pct_raw)
    pct = round(sum(_bat_pct_window) / len(_bat_pct_window), 1)

    eta_charge, remaining = _measured_eta(pct, direction)
    kind = "measured" if (eta_charge is not None or remaining is not None) else None
    if kind is None:
        eta_charge, remaining = _model_eta(pct, direction, current_a)
        kind = "model" if (eta_charge is not None or remaining is not None) else None

    if direction:
        state = "charging"
    elif plugged and pct >= 95:
        state = "full"
        eta_charge = None
    else:
        state = "on_battery"
    if state != "charging":
        eta_charge = None
    if state != "on_battery":
        remaining = None
    if state == "full":
        kind = None

    return {
        "available": True,
        "state": state,
        "level": _level_for(pct),
        "source": source,
        "model": model,
        "percentage": pct,
        "plugged": plugged,
        "charging": direction,
        "eta_charge_minutes": eta_charge,
        "remaining_minutes": remaining,
        "estimate_kind": kind,
        "stale": False,
        "updated_at": time.time(),
        "message": message,
        "capacity_mah": config.BATTERY_CAPACITY_MAH,
    }


def _poll_pisugar_once() -> Optional[Dict[str, Any]]:
    """Return a fresh reading, or None if no battery data could be read."""
    with bat_i2c_lock:
        # 1) Preferred source: pisugar-server TCP socket (supports PiSugar 2, 2 Pro and 3)
        pct_raw = _pisugar_socket_query("get battery")
        if pct_raw is not None:
            try:
                pct = float(pct_raw)
                plugged_raw = _pisugar_socket_query("get battery_power_plugged")
                charging_raw = _pisugar_socket_query("get battery_charging")
                model = _pisugar_socket_query("get model")
                cur_raw = _pisugar_socket_query("get battery_i")
                current_a: Optional[float] = None
                try:
                    current_a = float(cur_raw) if cur_raw is not None else None
                except ValueError:
                    current_a = None
                plugged = (plugged_raw or "").lower() == "true"
                charging = (charging_raw or "").lower() == "true"
                return _build_reading(
                    "pisugar-server", model, pct, plugged, charging, current_a,
                    f"{model or 'PiSugar'} connected",
                )
            except ValueError:
                pass

        # 2) Fallback: direct i2cget probe (PiSugar 3 register map)
        if shutil.which("i2cget"):
            try:
                out = subprocess.check_output(
                    ["i2cget", "-y", str(config.PISUGAR_I2C_BUS), str(config.PISUGAR_I2C_ADDR), "0x2a"],
                    text=True, timeout=1.5, stderr=subprocess.DEVNULL,
                ).strip()
                pct = float(int(out, 16))
                plugged = None
                charging = None
                try:
                    st_hex = subprocess.check_output(
                        ["i2cget", "-y", str(config.PISUGAR_I2C_BUS), str(config.PISUGAR_I2C_ADDR), "0x02"],
                        text=True, timeout=1.5, stderr=subprocess.DEVNULL,
                    ).strip()
                    st_val = int(st_hex, 16)
                    plugged = bool(st_val & 0x80)
                    charging = bool(st_val & 0x40)
                except Exception:
                    pass
                return _build_reading(
                    "i2cget", "PiSugar 3", pct, plugged, charging, None,
                    "PiSugar connected via I2C",
                )
            except Exception:
                pass
    return None


def _battery_poller_loop() -> None:
    global _bat_cache, _bat_fail_count
    while True:
        try:
            res = _poll_pisugar_once()
        except Exception as exc:  # never let the poller thread die
            log.warning("Battery poll failed: %s", exc)
            res = None
        with _bat_cache_lock:
            if res is not None:
                _bat_fail_count = 0
                _bat_cache = res
            else:
                _bat_fail_count += 1
                addr = _detected_pisugar_addr()
                if _bat_cache.get("available"):
                    stale_copy = dict(_bat_cache)
                    stale_copy["stale"] = True
                    if _bat_fail_count >= 3:
                        stale_copy["state"] = "unavailable"
                        stale_copy["message"] = "Battery signal lost (showing last reading)"
                    _bat_cache = stale_copy
                elif addr:
                    _bat_cache = _empty_battery(
                        "unavailable",
                        f"PiSugar detected on I2C ({addr}) but no readings: install/start pisugar-server "
                        "(see docs/HARDWARE.md).",
                    )
                else:
                    _bat_cache = _empty_battery()
        time.sleep(config.BATTERY_POLL_SEC)


def start_battery_poller() -> None:
    global _poller_started
    if _poller_started:
        return
    _poller_started = True
    t = threading.Thread(target=_battery_poller_loop, name="battery-poller", daemon=True)
    t.start()


def get_battery_snapshot() -> Dict[str, Any]:
    with _bat_cache_lock:
        snap = dict(_bat_cache)
    ts = snap.get("updated_at")
    if snap.get("available") and ts and (time.time() - ts) > (config.BATTERY_POLL_SEC * 4):
        snap["stale"] = True
    return snap
