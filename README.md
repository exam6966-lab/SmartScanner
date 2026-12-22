# SmartScanner

Handheld **A4 Document Scanner** and **Live Monitor** designed specifically for **Raspberry Pi Zero 2 W (512 MB RAM)** and **Arducam 64MP Hawkeye**, with optional **PiSugar 2** battery/UPS support.

100% controlled from any phone or laptop browser (no screen or physical buttons required).

---

## Key Features

- **Handheld A4 Scanner**
  - Fast `720p` Autofocus-Lock before switching to still capture (~0.6s AF instead of ~39s in high-res mode).
  - Selectable capture resolutions tuned for 512 MB RAM: **5MP, 8MP, 10MP (default, full 4:3 FOV), and 12MP** (with RAM guard).
  - Scan processing modes: **Original**, **Enhanced Doc** (fast 1/8-scale illumination normalization for white background and crisp Arabic/English text), and **B&W Crisp**.
  - **Auto-Crop & Perspective Correction** on a downscaled copy: A4 ratio check, border-clipping detection, small safety margin, and a clear message with full-frame fallback when the edges are not found.
  - Modes: Original, Enhanced Doc (gray), **Enhanced Color**, B&W Crisp.
  - Viewer: zoom (wheel, pinch, +/-), pan, rotate (saved to the file), previous/next, delete.
  - Handheld **"Hold steady"** capture overlay, shutter flash, and **blur warning** check.
- **YouTube-Style Live Monitor**
  - Fullscreen-capable single-producer **MJPEG** stream shared across viewers.
  - Stream quality presets: **360p (8 fps)**, **480p (12 fps, default)**, and **720p (10 fps)**.
  - Fill/Fit view, A4 framing guide, **Motion Wake** switch (On = Standby, Off = Deep Idle), Rotate 90 deg, manual **Autofocus**, online/last-seen status, and admin-confirmed **Shutdown / Reboot**.
- **Two Explicit Low-Power Sleep Modes**
  - **Motion Standby:** Keeps camera open at tiny `320x240` YUV420 Y-plane (`1-2 fps`, ~4-8% total CPU) and wakes automatically on motion.
  - **Deep Idle:** Completely stops the camera (~0% CPU) when pressing Stop Stream with Auto-Wake disabled.
- **Collapsible Scans Sidebar Gallery**
  - Strictly monotonic **SQLite** ordering (`5MP-IMG-1`, `10MP-IMG-2`, ... resolution + one global counter) - always newest first even without internet or RTC.
  - Fast cached thumbnails, preview modal, direct browser download, single & bulk delete, and storage usage bar (`80%` warn / `90%` safe stop / optional auto-prune).
- **Accounts & Roles**
  - Default login: `admin` / `admin` (with first-login change warning banner).
  - Up to **5 users total**: `admin` (full control) and `user` (stream, capture, view/download/delete scans).
- **Power, Battery & Thermal Guard**
  - CPU temperature, under-voltage/throttle flags, CPU/RAM/Swap/Disk, uptime.
  - Thermal protection: warns at `65 C`, downgrades stream at `75 C`, recovers below `68 C`.
  - Ready for **PiSugar 2** via centralized cached poller (`pisugar-server` or `i2cget`, `BATTERY_POLL_SEC=10`). Battery icon with percentage, time left / time to full, low-battery alerts (20% / 10%) and an optional cancellable safe shutdown at 5%. Install `pisugar-server` for PiSugar 2 (see docs/HARDWARE.md).
- **Networking & Remote Updates**
  - Local access: `http://smartscanner.local` (port 80)
  - Remote access: **Tailscale** (encrypted, zero port forwarding)
  - In-app **Wi-Fi switcher** with automatic rollback on wrong password + automatic **`SmartScanner-Setup` hotspot** fallback if disconnected on boot.
  - Admin **Check & Apply Updates** from GitHub releases with automatic backup and rollback (`update.sh`).

---

## Modes, recording and benchmarks

- **Scanner mode:** live view and capture share one camera configuration at the chosen resolution (5/8/10/12MP), so the framing in the preview is what you get.
- **Camera mode:** 720p or 1080p surveillance view, 5MP/8MP photos, Smart Standby with Motion Wake (Wi-Fi stays connected).
- **Recording:** manual, in both modes (needs `ffmpeg`, installed by `install.sh`). Files are in `data/videos/` and appear in the Videos tab.
- **Measure heat, power and resources:** stop the service, run `./venv/bin/python benchmark.py`, then start the service again. See `docs/ARCHITECTURE.md`.

## Single-Step Installation

```bash
git clone https://github.com/exam6966-lab/SmartScanner.git
cd SmartScanner
sudo ./install.sh
```

Run diagnostics anytime:

```bash
sudo ./doctor.sh
```

---

## Verified Hardware Benchmarks (Pi Zero 2 W, Bookworm 32-bit)

| Resolution | Dimensions | Est. A4 DPI | Capture | Processing | Total | Min Free RAM |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: |
| 5MP | 2592x1944 | 188 | 0.78s | 1.08s | 1.86s | 218 MB |
| 8MP | 3264x2448 | 237 | 1.08s | 1.34s | 2.41s | 185 MB |
| **10MP (default)** | **3648x2736** | **265** | **1.09s** | **1.62s** | **2.72s** | **166 MB** |
| 12MP | 4000x3000 | 290 | 1.27s | 1.94s | 3.21s | 101 MB |

| Stream Mode | Actual FPS | Frame Size | Total CPU (4 cores) | Temp |
| :--- | :---: | :---: | :---: | :---: |
| 640x480 @ 12fps | 11.2 fps | 16 KB | 14.8% | 44.0 C |
| 1280x720 @ 10fps | 10.0 fps | 37 KB | 20.1% | 45.6 C |
| Standby 320x240 @ 2fps | 2.0 fps | Y-plane | 7.8% | 48.3 C |

See [docs/HARDWARE.md](docs/HARDWARE.md) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for full details.

---

## Security Notes

- Change the default `admin` / `admin` password immediately after first login.
- Prefer **Tailscale** instead of opening router ports.
- Do **not** commit `config.env`, `data/`, or secrets to GitHub (already excluded in `.gitignore`).

---

## Handheld tips

- Use a dark, matte surface and good room light; keep fingers and shadows off the page.
- Hold the camera about 25-40 cm away and fit the whole page inside the A4 guide.
- Press Capture and stay still until the flash; the preview and the capture share the same 4:3 field of view.

See [CHANGELOG.md](CHANGELOG.md) and [docs/UPDATING.md](docs/UPDATING.md).
