# SmartScanner Architecture & Technology Choices

## Why This Stack (No Docker)

On a **Raspberry Pi Zero 2 W (512 MB RAM)**, Docker adds container daemon RAM overhead and complicates direct access to `libcamera`/`picamera2`, `NetworkManager` hotspot switching, `I2C` battery polling, and safe `shutdown`. Instead, SmartScanner uses:

- **Python `venv` (`--system-site-packages`)** for clean isolation with zero extra memory overhead.
- **`Flask` + `Waitress`** instead of `FastAPI` - lighter memory footprint, simpler threading for shared MJPEG streaming, and direct locking around camera and I2C access.
- **`HTML + CSS + Vanilla JS`** - zero build step, instant loading on mobile browsers, minimal RAM usage.
- **`SQLite` (WAL mode)** - embedded single-file DB for users, settings, and monotonic scan IDs (`5MP-IMG-1`, `10MP-IMG-2`, ... one global counter) independent of system clock accuracy.
- **`picamera2` + `libcamera`** - native driver stack for Arducam 64MP Hawkeye with fast `720p` AF-lock before still capture.
- **`OpenCV` + `NumPy`** - downscaled quad detection/perspective warp, 1/8-scale illumination normalization (10-20x faster than full-resolution Gaussian blur), Laplacian shake detection, and YUV420 Y-plane motion detection.
- **`NetworkManager` (`nmcli`) + `Tailscale`** - zero-code Wi-Fi switching, automatic `SmartScanner-Setup` hotspot fallback with rollback, and encrypted remote access.
- **`systemd`** - auto-start on boot, `WatchdogSec=60`, and `MemoryMax=360M` safety ceiling.

## Module Overview

| File | Responsibility |
| :--- | :--- |
| `app.py` | Flask + Waitress web server, auth, rate limiting, REST API, MJPEG stream, `sd_notify` watchdog |
| `config.py` | Environment config loader (`/etc/smartscanner/config.env`) |
| `db.py` | SQLite persistence (users, settings, monotonic image sequence) |
| `camera_engine.py` | Single-producer camera loop, fast AF-lock, thermal guard, `active` / `motion_standby` / `deep_idle` states |
| `scanner_proc.py` | A4 paper detection (multi-method, ratio-checked), perspective warp, text-safe illumination normalization, adaptive levels, Enhanced/Color/B&W modes, blur check, thumbnails, rotation |
| `migrate_names.py` | One-time rename of legacy `IMG_N.jpg` files to `<quality>-IMG-<N>.jpg` with backup and `--rollback` |
| `apply-system-files.sh` | Renders systemd units and sudoers, migrates `config.env` (called by install and update) |
| `cleanup-legacy.sh` | Archives the old Pi Scanner service and folders to `~/old-backup/` |
| `health.py` | Cached system sensors and centralized PiSugar 2 I2C poller |
| `network_mgr.py` | `nmcli` Wi-Fi scan/connect with rollback, hotspot fallback, Tailscale status |
| `updater.py` | GitHub release checker and safe updater wrapper |
| `install.sh` | Single-step installer and systemd setup |
| `doctor.sh` | System diagnostics script |
| `update.sh` | Git update script with backup and automatic rollback |
| `hotspot-guard.sh` | Boot-time Wi-Fi check launching `SmartScanner-Setup` if disconnected |

## Field of view and framing

Preview (360p/480p) and capture both use the full 4:3 sensor field of view (`ScalerCrop` = whole sensor), so the
preview shows exactly what is captured. 720p is 16:9 and crops the view; the UI says so. The A4 guide is drawn
inside the visible part of the frame, so anything inside the guide is guaranteed to be in the capture.

## Motion Wake

The switch next to Start/Stop Stream decides what Stop Stream does: **On** = Standby (320x240 Y-plane at 1-2 fps,
wakes after several consecutive moving frames and ignores uniform lighting jumps), **Off** = Deep Idle (camera fully stopped,
only Start Stream or Capture wakes it). It applies immediately, also while stopped. Default: Off.

## Device modes (v1.2)

| | Scanner | Camera |
|---|---|---|
| Camera configuration | `main` = capture size (YUV420), `lores` = 1280x960 live view, 2 buffers | `main` = 1280x720 or 1920x1080 (YUV420), 4 buffers |
| Live view source | `lores` (ISP downscale of the same frame) | `main` |
| Photo | full-resolution frame of the running configuration (no mode switch) | 5MP or 8MP via a short still mode, or the current frame while recording |
| Frame rate | sensor limited to ~6 fps (4 fps while recording preview) | 10 fps (720p) / 6 fps (1080p) view; sensor 20 / 15 fps while recording |
| Recording | H.264 from `lores` (1280x960 @ 10 fps) | H.264 from `main` (720p 3 Mbit/s, 1080p 5 Mbit/s) |

Why the live view and the capture match: both come from the same request of the same configuration, so they share the sensor mode, field of view, exposure, white balance and focus. If that configuration cannot be allocated (not enough CMA/RAM) the engine falls back for the session to the older "stop preview, take a still" capture and logs the reason.

Thermal guard: at `TEMP_CRIT_C` the Camera view drops to 720p and all frame rates halve; recovery at `TEMP_RECOVER_C`.

Frame rates and bitrates are constants in `camera_engine.py`, adjustable by the variables `CAM_720_PREVIEW_FPS`, `CAM_1080_RECORD_FPS`, `SCANNER_PREVIEW_FPS` and so on in `config.env`.

## Measuring heat, power and resources

`benchmark.py` drives the real camera engine through 11 scenarios (idle, standby, camera 720p/1080p view and recording, scanner 5/8/10MP view, scanner recording, scan burst) and records temperature, throttle flags, CPU, free RAM, frame rate and battery current. Run it with the service stopped:

```
sudo systemctl stop smartscanner
./venv/bin/python benchmark.py --secs 120
sudo systemctl start smartscanner
```

Results are in `~/smartscanner-benchmark/<timestamp>/` (`summary.md`, `summary.json`, `samples.csv`). Battery current and runtime estimates need a readable PiSugar; without it those columns show `n/a`.
