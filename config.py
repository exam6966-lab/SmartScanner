"""Centralized configuration loader for SmartScanner."""

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def _load_env_file(path: Path) -> None:
    if not path.is_file():
        return
    try:
        for raw_line in path.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val
    except OSError:
        pass


_cfg_dir = Path(os.environ.get("SMARTSCANNER_CONFIG_DIR", "/etc/smartscanner"))
_load_env_file(_cfg_dir / "config.env")
_load_env_file(BASE_DIR / "config.env")


def _get_bool(key: str, default: bool) -> bool:
    val = os.environ.get(key)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _get_int(key: str, default: int) -> int:
    try:
        return int(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


def _get_float(key: str, default: float) -> float:
    try:
        return float(os.environ.get(key, default))
    except (TypeError, ValueError):
        return default


HOST = os.environ.get("HOST", "0.0.0.0")
PORT = _get_int("PORT", 80)
MAX_STREAM_VIEWERS = _get_int("MAX_STREAM_VIEWERS", 3)
SESSION_DAYS = _get_int("SESSION_DAYS", 14)
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "auto").strip().lower()

DEFAULT_ADMIN_USER = os.environ.get("DEFAULT_ADMIN_USER", "admin")
DEFAULT_ADMIN_PASS = os.environ.get("DEFAULT_ADMIN_PASS", "admin")
MAX_USERS = _get_int("MAX_USERS", 5)

DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
SCANS_DIR = DATA_DIR / "scans"
THUMBS_DIR = DATA_DIR / "thumbs"
VIDEOS_DIR = DATA_DIR / "videos"
DB_PATH = DATA_DIR / "smartscanner.db"
SECRET_PATH = DATA_DIR / "flask.secret"
CONFIG_FILE = _cfg_dir / "config.env"

STORAGE_WARN_PCT = _get_float("STORAGE_WARN_PCT", 80.0)
STORAGE_CRIT_PCT = _get_float("STORAGE_CRIT_PCT", 90.0)
STORAGE_MIN_FREE_GB = _get_float("STORAGE_MIN_FREE_GB", 2.0)
AUTO_PRUNE_DEFAULT = _get_bool("AUTO_PRUNE_DEFAULT", False)

DEFAULT_STREAM_QUALITY = os.environ.get("DEFAULT_STREAM_QUALITY", "480p")
DEFAULT_DEVICE_MODE = os.environ.get("DEFAULT_DEVICE_MODE", "scanner")
DEFAULT_CAMERA_RES = os.environ.get("DEFAULT_CAMERA_RES", "720p")
DEFAULT_CAMERA_SNAP = os.environ.get("DEFAULT_CAMERA_SNAP", "5MP")
DEFAULT_CAPTURE_QUALITY = os.environ.get("DEFAULT_CAPTURE_QUALITY", "10MP")
DEFAULT_CAPTURE_MODE = os.environ.get("DEFAULT_CAPTURE_MODE", "enhanced")
DEFAULT_AUTO_CROP = _get_bool("DEFAULT_AUTO_CROP", True)
DEFAULT_ROTATION = _get_int("DEFAULT_ROTATION", 0)
MIN_MEM_MB_12MP = _get_int("MIN_MEM_MB_12MP", 140)
# Video recording (manual) and live-preview pacing
RECORD_MAX_MIN = _get_int("RECORD_MAX_MIN", 30)
RECORD_PREVIEW_FPS = _get_float("RECORD_PREVIEW_FPS", 4.0)
SCANNER_PREVIEW_W = _get_int("SCANNER_PREVIEW_W", 1280)
SCANNER_PREVIEW_H = _get_int("SCANNER_PREVIEW_H", 960)
SCANNER_PREVIEW_FPS = _get_float("SCANNER_PREVIEW_FPS", 6.0)
SCANNER_RECORD_FPS = _get_float("SCANNER_RECORD_FPS", 10.0)
CAM_720_PREVIEW_FPS = _get_float("CAM_720_PREVIEW_FPS", 10.0)
CAM_720_RECORD_FPS = _get_float("CAM_720_RECORD_FPS", 20.0)
CAM_1080_PREVIEW_FPS = _get_float("CAM_1080_PREVIEW_FPS", 6.0)
CAM_1080_RECORD_FPS = _get_float("CAM_1080_RECORD_FPS", 15.0)
# Set to 0 to force the old "switch to still mode" capture path in Scanner mode
SCANNER_UNIFIED = _get_bool("SCANNER_UNIFIED", True)

BLUR_THRESHOLD = _get_float("BLUR_THRESHOLD", 45.0)
AF_SETTLE_SEC = _get_float("AF_SETTLE_SEC", 0.6)
# Frames discarded after the still mode starts so auto-exposure and white balance can converge
AE_SETTLE_FRAMES = _get_int("AE_SETTLE_FRAMES", 4)
# Exposure compensation (EV) that favours a white paper background
EXPOSURE_BIAS_EV = _get_float("EXPOSURE_BIAS_EV", 0.3)
# Prefer shorter shutter times for handheld captures (less motion blur, slightly more gain noise)
STILL_SHORT_EXPOSURE = _get_bool("STILL_SHORT_EXPOSURE", True)
# Paper detection: allowed deviation from the A4 aspect ratio (1 : 1.414) and minimum page area
A4_RATIO_TOL = _get_float("A4_RATIO_TOL", 0.10)
MIN_PAPER_AREA_PCT = _get_float("MIN_PAPER_AREA_PCT", 30.0)
PAPER_MARGIN_PCT = _get_float("PAPER_MARGIN_PCT", 1.5)

SLEEP_TIMEOUT_SEC = _get_int("SLEEP_TIMEOUT_SEC", 180)
MOTION_WAKE_ENABLED = _get_bool("MOTION_WAKE_ENABLED", False)
# Consecutive motion frames required before waking, and quiet period after Stop Stream
MOTION_WAKE_FRAMES = max(1, _get_int("MOTION_WAKE_FRAMES", 3))
MOTION_COOLDOWN_SEC = _get_float("MOTION_COOLDOWN_SEC", 3.0)
MOTION_SENSITIVITY = _get_int("MOTION_SENSITIVITY", 18)
MOTION_POLL_FPS = _get_float("MOTION_POLL_FPS", 1.5)

TEMP_WARN_C = _get_float("TEMP_WARN_C", 65.0)
TEMP_CRIT_C = _get_float("TEMP_CRIT_C", 75.0)
TEMP_RECOVER_C = _get_float("TEMP_RECOVER_C", 68.0)

BATTERY_POLL_SEC = max(5, _get_int("BATTERY_POLL_SEC", 10))
PISUGAR_HOST = os.environ.get("PISUGAR_HOST", "127.0.0.1")
PISUGAR_PORT = _get_int("PISUGAR_PORT", 8423)
PISUGAR_I2C_BUS = _get_int("PISUGAR_I2C_BUS", 1)
# PiSugar 3 uses 0x57; PiSugar 2 / 2 Pro normally answer at 0x75 (confirm with: sudo i2cdetect -y 1)
PISUGAR_I2C_ADDR = os.environ.get("PISUGAR_I2C_ADDR", "0x57")
PISUGAR_PROBE_ADDRS = [
    a.strip() for a in os.environ.get("PISUGAR_PROBE_ADDRS", "0x75,0x57").split(",") if a.strip()
]
BATTERY_CAPACITY_MAH = _get_int("BATTERY_CAPACITY_MAH", 1200)
# Used for the runtime estimate until a measured discharge rate is available
BATTERY_EST_DRAW_MA = _get_int("BATTERY_EST_DRAW_MA", 450)
BATTERY_LOW_PCT = _get_float("BATTERY_LOW_PCT", 20.0)
BATTERY_CRIT_PCT = _get_float("BATTERY_CRIT_PCT", 10.0)
BATTERY_SHUTDOWN_PCT = _get_float("BATTERY_SHUTDOWN_PCT", 5.0)
BATTERY_SHUTDOWN_GRACE_SEC = _get_int("BATTERY_SHUTDOWN_GRACE_SEC", 60)

HOTSPOT_SSID = os.environ.get("HOTSPOT_SSID", "SmartScanner-Setup")
HOTSPOT_PASS = os.environ.get("HOTSPOT_PASS", "")
HOTSPOT_BOOT_WAIT_SEC = _get_int("HOTSPOT_BOOT_WAIT_SEC", 75)
WIFI_CONNECT_TIMEOUT_SEC = _get_int("WIFI_CONNECT_TIMEOUT_SEC", 25)
LOCAL_HOSTNAME = os.environ.get("LOCAL_HOSTNAME", "smartscanner")

GITHUB_REPO = os.environ.get("GITHUB_REPO", "").strip()


def _read_version() -> str:
    """The VERSION file shipped with the code is authoritative (config.env must not pin it)."""
    try:
        val = (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip()
        if val:
            return val
    except OSError:
        pass
    return "0.0.0"


APP_VERSION = _read_version()


def ensure_dirs() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    SCANS_DIR.mkdir(parents=True, exist_ok=True)
    THUMBS_DIR.mkdir(parents=True, exist_ok=True)
    VIDEOS_DIR.mkdir(parents=True, exist_ok=True)
