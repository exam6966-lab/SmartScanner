# Changelog

## 1.2.0

- Two device modes with a Scanner / Camera switch in the top bar (the last used mode is remembered).
- Scanner mode: the live view and the capture now come from ONE camera configuration (same sensor mode, field of view, exposure and focus). The preview is a 4:3 downscaled copy made by the ISP; a capture is a full-resolution frame of that same running setup, so the framing you see is exactly what is saved, and captures no longer need a mode switch. Resolution 5/8/10/12MP applies to both.
- Camera (surveillance) mode: 720p or 1080p view with a limited frame rate to save heat and power, photos limited to 5MP or 8MP, Smart Standby / Motion Wake unchanged (Wi-Fi stays on).
- Manual video recording in both modes (hardware H.264 encoder, MP4 via ffmpeg): record button, timer, Videos tab with playback, download and delete; automatic stop after `RECORD_MAX_MIN` minutes or when storage is almost full; unfinished files after a power loss are marked incomplete.
- `benchmark.py`: measures temperature, throttling, CPU, RAM, frame rate and (with a PiSugar) battery current for every scenario and writes a table.
- `camera_diag.py`: prints the field of view actually used by each configuration.
- Battery pill always shows its state and opens the power details when clicked.
- Installer adds `ffmpeg`; `doctor.sh` checks ffmpeg and the hardware encoder.

## 1.1.0

- Scanner quality: text-safe background estimate, adaptive levels, light sharpening, noise-safe division, Enhanced Color mode, exposure/white-balance settling and white-biased exposure before capture.
- Framing: preview and capture share the 4:3 full-sensor field of view; A4 guide; multi-method paper detection with A4 ratio check, margin and clear "paper edges not detected / touches frame edge" notes.
- Names: `<quality>-IMG-<N>` (global counter) for display, files and thumbnails; automatic one-time migration with backup and `--rollback`.
- Live view fills the available space (Fill/Fit, fullscreen); topbar and sidebar no longer clip.
- Image viewer: zoom, pan, pinch, rotate (saved), previous/next, delete, keyboard shortcuts.
- Gallery shows new scans immediately; cached thumbnails; timing written to the log.
- Battery: icon, percentage, time left / to full, low alerts, clear states, optional cancellable safe shutdown at 5%.
- Remember me on the login page.
- Shutdown: permission check, double confirmation, shutting-down / powered-off screens; optional GPIO button documented.
- Service no longer waits for the network, runs on port 80, legacy Pi Scanner cleanup, doctor checks (port, boot time, sudo, English-only).
- Motion Wake switch next to Start/Stop Stream (default Off, immediate, sensitivity, anti-false-wake).
- Update flow: runs outside the service cgroup, health check, rollback; `VERSION` file is the single version source.
