# Changelog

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
