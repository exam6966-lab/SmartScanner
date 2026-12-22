"""SmartScanner web server (Flask + Waitress) for Raspberry Pi Zero 2 W."""

import functools
import logging
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Dict, List

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)

import camera_engine
import config
import db
import health
import migrate_names
import network_mgr
import scanner_proc
import updater

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("smartscanner.app")


def _load_or_create_secret() -> str:
    config.ensure_dirs()
    if config.SECRET_PATH.is_file():
        val = config.SECRET_PATH.read_text(encoding="utf-8").strip()
        if len(val) >= 32:
            return val
    val = secrets.token_hex(32)
    config.SECRET_PATH.write_text(val, encoding="utf-8")
    try:
        os.chmod(config.SECRET_PATH, 0o600)
    except OSError:
        pass
    return val


def _sd_notify(msg: str) -> None:
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.connect(addr)
            sock.sendall(msg.encode("ascii"))
    except OSError:
        pass


def _watchdog_loop() -> None:
    while True:
        _sd_notify("WATCHDOG=1")
        time.sleep(20)


# Initialize storage & hardware services
config.ensure_dirs()
db.init_db()
try:
    _mig = migrate_names.run()
    if _mig["migrated"]:
        log.info("Renamed %s legacy image(s); backup at %s", _mig["migrated"], _mig["backup"])
except Exception as _exc:  # never block startup on a cosmetic migration
    log.error("Image name migration failed: %s", _exc)
health.start_battery_poller()
cam = camera_engine.CameraEngine()

app = Flask(__name__, template_folder="templates", static_folder="static")
app.secret_key = _load_or_create_secret()
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=config.SESSION_DAYS)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
if config.COOKIE_SECURE == "true":
    app.config["SESSION_COOKIE_SECURE"] = True

# Lightweight in-memory brute-force rate limiter
_login_lock = threading.Lock()
_login_attempts: Dict[str, List[float]] = {}
MAX_LOGIN_ATTEMPTS = 5
LOGIN_WINDOW_SEC = 60.0


def _check_rate_limit(ip: str) -> bool:
    now = time.time()
    with _login_lock:
        hist = [t for t in _login_attempts.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
        _login_attempts[ip] = hist
        return len(hist) < MAX_LOGIN_ATTEMPTS


def _record_failed_login(ip: str) -> None:
    now = time.time()
    with _login_lock:
        hist = [t for t in _login_attempts.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
        hist.append(now)
        _login_attempts[ip] = hist


def _clear_failed_logins(ip: str) -> None:
    with _login_lock:
        _login_attempts.pop(ip, None)


def _current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    return db.get_user_by_id(int(uid))


def login_required(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        user = _current_user()
        if not user:
            if request.path.startswith("/api/") or request.path == "/stream.mjpg":
                return jsonify({"error": "Authentication required."}), 401
            return redirect(url_for("login_page"))
        return fn(*args, **kwargs)
    return wrapper


def admin_required(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        user = _current_user()
        if not user:
            return jsonify({"error": "Authentication required."}), 401
        if user["role"] != "admin":
            return jsonify({"error": "Admin privileges required."}), 403
        return fn(*args, **kwargs)
    return wrapper


# ---- Pages ----

@app.route("/login")
def login_page():
    if _current_user():
        return redirect(url_for("index_page"))
    return render_template("login.html", version=config.APP_VERSION)


@app.route("/")
@login_required
def index_page():
    user = _current_user()
    return render_template(
        "index.html",
        user=user,
        version=config.APP_VERSION,
        max_users=config.MAX_USERS,
        camera_presets=camera_engine.CAMERA_PRESETS,
        capture_presets=camera_engine.CAPTURE_PRESETS,
    )


# ---- Auth API ----

@app.route("/api/login", methods=["POST"])
def api_login():
    ip = request.remote_addr or "unknown"
    if not _check_rate_limit(ip):
        return jsonify({"error": "Too many failed attempts. Please wait 60 seconds."}), 429
    data = request.get_json(silent=True) or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    user = db.authenticate_user(username, password)
    if not user:
        _record_failed_login(ip)
        return jsonify({"error": "Invalid username or password."}), 401
    _clear_failed_logins(ip)
    remember = bool(data.get("remember"))
    session.clear()
    # Remember me: persistent cookie (SESSION_DAYS); otherwise the session ends when the browser closes
    session.permanent = remember
    session["user_id"] = user["id"]
    return jsonify({"ok": True, "user": user})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/me")
@login_required
def api_me():
    return jsonify({"user": _current_user()})


@app.route("/api/password", methods=["POST"])
@login_required
def api_change_password():
    user = _current_user()
    data = request.get_json(silent=True) or {}
    current_pw = data.get("current_password") or ""
    new_pw = data.get("new_password") or ""
    if not db.verify_user_password(user["id"], current_pw):
        return jsonify({"error": "Current password is incorrect."}), 400
    try:
        db.change_password(user["id"], new_pw)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "message": "Password updated successfully."})


@app.route("/api/users", methods=["GET"])
@admin_required
def api_list_users():
    return jsonify({"users": db.list_users(), "max_users": config.MAX_USERS})


@app.route("/api/users", methods=["POST"])
@admin_required
def api_create_user():
    data = request.get_json(silent=True) or {}
    try:
        created = db.create_user(
            username=data.get("username", ""),
            password=data.get("password", ""),
            role=data.get("role", "user"),
        )
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "user": created}), 201


@app.route("/api/users/<int:user_id>", methods=["DELETE"])
@admin_required
def api_delete_user(user_id: int):
    try:
        db.delete_user(user_id)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True})


# ---- Stream & Camera API ----

@app.route("/stream.mjpg")
@login_required
def stream_mjpg():
    st = cam.get_status()
    if st["active_viewers"] >= config.MAX_STREAM_VIEWERS:
        return jsonify({"error": "Maximum live viewers reached."}), 503
    return Response(
        cam.mjpeg_generator(),
        mimetype="multipart/x-mixed-replace; boundary=frame",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@app.route("/api/status")
@login_required
def api_status():
    sys_snap = health.get_system_snapshot()
    cam_snap = cam.get_status()
    settings = db.get_settings()
    return jsonify({
        "online": True,
        "version": config.APP_VERSION,
        "last_seen_iso": settings["last_seen_iso"],
        "system": sys_snap,
        "camera": cam_snap,
        "settings": {
            "capture_quality": settings["capture_quality"],
            "capture_mode": settings["capture_mode"],
            "auto_crop": settings["auto_crop"],
            "auto_prune": settings["auto_prune"],
            "battery_auto_shutdown": settings["battery_auto_shutdown"],
            "github_repo": settings["github_repo"],
        },
        "auto_shutdown": _auto_shutdown_status(),
    })


@app.route("/api/stream/start", methods=["POST"])
@login_required
def api_stream_start():
    cam.start_stream()
    return jsonify({"ok": True, "camera": cam.get_status()})


@app.route("/api/stream/stop", methods=["POST"])
@login_required
def api_stream_stop():
    try:
        new_state = cam.stop_stream()
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "state": new_state, "camera": cam.get_status()})


@app.route("/api/stream/quality", methods=["POST"])
@login_required
def api_stream_quality():
    """Camera-mode resolution (720p or 1080p). Kept under the old URL for compatibility."""
    data = request.get_json(silent=True) or {}
    try:
        q = cam.set_camera_resolution(data.get("quality", "720p"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "quality": q, "camera": cam.get_status()})


@app.route("/api/mode", methods=["POST"])
@login_required
def api_mode():
    """Switch between Scanner and Camera mode."""
    data = request.get_json(silent=True) or {}
    try:
        st = cam.set_device_mode(str(data.get("mode", "")))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "camera": st})


@app.route("/api/scanner/resolution", methods=["POST"])
@login_required
def api_scanner_resolution():
    """Scanner resolution: the live view and the capture share it."""
    data = request.get_json(silent=True) or {}
    try:
        q = cam.set_scanner_resolution(str(data.get("quality", "")))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    return jsonify({"ok": True, "quality": q, "camera": cam.get_status()})


@app.route("/api/snapshot", methods=["POST"])
@login_required
def api_snapshot():
    """Camera-mode photo (5MP / 8MP)."""
    user = _current_user()
    data = request.get_json(silent=True) or {}
    quality = data.get("quality")
    if quality in camera_engine.CAMERA_SNAP_QUALITIES:
        cam.set_camera_snapshot_quality(quality)
    try:
        saved = cam.capture_snapshot(quality, user["username"])
        return jsonify({"ok": True, "image": saved}), 201
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:
        return jsonify({"error": f"Photo failed: {exc}"}), 500


@app.route("/api/record/start", methods=["POST"])
@login_required
def api_record_start():
    user = _current_user()
    try:
        info = cam.start_recording(user["username"])
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:
        return jsonify({"error": f"Recording failed: {exc}"}), 500
    return jsonify({"ok": True, "recording": info, "camera": cam.get_status()})


@app.route("/api/record/stop", methods=["POST"])
@login_required
def api_record_stop():
    saved = cam.stop_recording()
    return jsonify({"ok": True, "video": saved, "camera": cam.get_status(), "disk": health.get_disk_status()})


# ---- Videos API ----

@app.route("/api/videos")
@login_required
def api_list_videos():
    return jsonify({"videos": db.list_videos(), "disk": health.get_disk_status()})


@app.route("/api/videos/<int:video_id>/file")
@login_required
def api_video_file(video_id: int):
    v = db.get_video(video_id)
    if not v:
        abort(404)
    # conditional=True gives HTTP range support so the browser can seek
    return send_from_directory(str(config.VIDEOS_DIR), v["filename"], mimetype="video/mp4", conditional=True)


@app.route("/api/videos/<int:video_id>/thumb")
@login_required
def api_video_thumb(video_id: int):
    v = db.get_video(video_id)
    if not v or not v["thumb_filename"]:
        abort(404)
    return _send_image(config.THUMBS_DIR, v["thumb_filename"])


@app.route("/api/videos/<int:video_id>/download")
@login_required
def api_video_download(video_id: int):
    v = db.get_video(video_id)
    if not v:
        abort(404)
    return send_from_directory(
        str(config.VIDEOS_DIR), v["filename"], mimetype="video/mp4",
        as_attachment=True, download_name=v["filename"],
    )


@app.route("/api/videos/delete", methods=["POST"])
@login_required
def api_delete_videos():
    data = request.get_json(silent=True) or {}
    try:
        ids = [int(x) for x in (data.get("ids") or [])]
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid video ID list."}), 400
    if not ids:
        return jsonify({"error": "No videos selected."}), 400
    st = cam.get_status().get("recording")
    if st and st["id"] in ids:
        return jsonify({"error": "Cannot delete a video that is being recorded."}), 409
    deleted = db.delete_videos_by_ids(ids)
    for item in deleted:
        for path in (config.VIDEOS_DIR / item["filename"], config.THUMBS_DIR / (item["thumb_filename"] or "")):
            try:
                if path.is_file():
                    path.unlink()
            except OSError:
                pass
    return jsonify({"ok": True, "deleted_count": len(deleted), "disk": health.get_disk_status()})


@app.route("/api/motion-wake", methods=["POST"])
@login_required
def api_motion_wake():
    """Motion Wake switch (works immediately, also while the stream is stopped)."""
    data = request.get_json(silent=True) or {}
    if "enabled" not in data and "level" not in data:
        return jsonify({"error": "Nothing to change."}), 400
    cur = cam.get_status()
    enabled = bool(data["enabled"]) if "enabled" in data else cur["motion_wake_enabled"]
    try:
        st = cam.set_motion_wake(enabled, data.get("level"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "camera": st})


@app.route("/api/rotate", methods=["POST"])
@login_required
def api_rotate():
    rot = cam.rotate_next()
    return jsonify({"ok": True, "rotation": rot})


@app.route("/api/refocus", methods=["POST"])
@login_required
def api_refocus():
    try:
        res = cam.refocus()
        return jsonify(res)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/capture", methods=["POST"])
@login_required
def api_capture():
    user = _current_user()
    data = request.get_json(silent=True) or {}
    settings = db.get_settings()
    quality = data.get("quality") or settings["capture_quality"]
    mode = data.get("mode") or settings["capture_mode"]
    auto_crop = bool(data["auto_crop"]) if "auto_crop" in data else settings["auto_crop"]

    # Persist last chosen scanner preferences
    if quality in camera_engine.CAPTURE_PRESETS:
        db.set_setting("capture_quality", quality)
    if mode in camera_engine.CAPTURE_MODES:
        db.set_setting("capture_mode", mode)
    db.set_setting("auto_crop", auto_crop)

    try:
        saved = cam.capture_scan(
            quality=quality,
            mode=mode,
            auto_crop=auto_crop,
            username=user["username"],
        )
        return jsonify({"ok": True, "image": saved}), 201
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 503
    except Exception as exc:
        return jsonify({"error": f"Capture failed: {exc}"}), 500


# ---- Images Gallery API ----

@app.route("/api/images")
@login_required
def api_list_images():
    images = db.list_images(limit=500)
    disk = health.get_disk_status()
    return jsonify({"images": images, "disk": disk})


def _send_image(directory: Path, filename: str):
    """Serve an image. Requests carrying a revision (?v=) are immutable and cached for a year."""
    cached = request.args.get("v") is not None
    resp = send_from_directory(
        str(directory), filename, mimetype="image/jpeg", max_age=31536000 if cached else 0
    )
    resp.headers["Cache-Control"] = (
        "private, max-age=31536000, immutable" if cached else "private, no-cache"
    )
    return resp


@app.route("/api/images/<int:image_id>/file")
@login_required
def api_image_file(image_id: int):
    img = db.get_image(image_id)
    if not img:
        abort(404)
    return _send_image(config.SCANS_DIR, img["filename"])


@app.route("/api/images/<int:image_id>/thumb")
@login_required
def api_image_thumb(image_id: int):
    img = db.get_image(image_id)
    if not img:
        abort(404)
    return _send_image(config.THUMBS_DIR, img["thumb_filename"])


_rotate_lock = threading.Lock()


@app.route("/api/images/<int:image_id>/rotate", methods=["POST"])
@login_required
def api_rotate_image(image_id: int):
    """Rotate a saved scan by 90 degrees (saved into the file and its thumbnail)."""
    data = request.get_json(silent=True) or {}
    direction = data.get("direction", "right")
    if direction not in ("left", "right"):
        return jsonify({"error": "Direction must be 'left' or 'right'."}), 400
    img = db.get_image(image_id)
    if not img:
        return jsonify({"error": "Image not found."}), 404
    scan_path = config.SCANS_DIR / img["filename"]
    thumb_path = config.THUMBS_DIR / img["thumb_filename"]
    if not scan_path.is_file():
        return jsonify({"error": "Image file is missing on disk."}), 404
    with _rotate_lock:
        try:
            w, h = scanner_proc.rotate_saved_image(scan_path, thumb_path, clockwise=(direction == "right"))
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 500
        updated = db.update_image_after_edit(image_id, w, h, scan_path.stat().st_size)
    return jsonify({"ok": True, "image": updated})


@app.route("/api/client-timing", methods=["POST"])
@login_required
def api_client_timing():
    """Browser-measured capture-to-gallery latency, written to the service log."""
    data = request.get_json(silent=True) or {}
    try:
        log.info(
            "gallery timing %s: capture_request=%sms thumb_visible_after_response=%sms",
            str(data.get("name", "?"))[:40],
            int(data.get("capture_ms", -1)),
            int(data.get("visible_ms", -1)),
        )
    except (TypeError, ValueError):
        pass
    return jsonify({"ok": True})


@app.route("/api/images/<int:image_id>/download")
@login_required
def api_image_download(image_id: int):
    img = db.get_image(image_id)
    if not img:
        abort(404)
    return send_from_directory(
        str(config.SCANS_DIR),
        img["filename"],
        mimetype="image/jpeg",
        as_attachment=True,
        download_name=img["filename"],
    )


@app.route("/api/images/delete", methods=["POST"])
@login_required
def api_delete_images():
    data = request.get_json(silent=True) or {}
    raw_ids = data.get("ids") or []
    try:
        ids = [int(x) for x in raw_ids]
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid image ID list."}), 400
    if not ids:
        return jsonify({"error": "No images selected."}), 400
    deleted = db.delete_images_by_ids(ids)
    for item in deleted:
        for path in (
            config.SCANS_DIR / item["filename"],
            config.THUMBS_DIR / item["thumb_filename"],
        ):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
    return jsonify({"ok": True, "deleted_count": len(deleted), "disk": health.get_disk_status()})


# ---- Settings API ----

@app.route("/api/settings", methods=["GET"])
@login_required
def api_get_settings():
    return jsonify({"settings": db.get_settings()})


@app.route("/api/settings", methods=["POST"])
@admin_required
def api_update_settings():
    data = request.get_json(silent=True) or {}
    if "sleep_timeout_sec" in data:
        db.set_setting("sleep_timeout_sec", max(30, min(3600, int(data["sleep_timeout_sec"]))))
    if "motion_wake_enabled" in data:
        db.set_setting("motion_wake_enabled", bool(data["motion_wake_enabled"]))
    if "motion_sensitivity" in data:
        db.set_setting("motion_sensitivity", max(5, min(60, int(data["motion_sensitivity"]))))
    if "auto_crop" in data:
        db.set_setting("auto_crop", bool(data["auto_crop"]))
    if "auto_prune" in data:
        db.set_setting("auto_prune", bool(data["auto_prune"]))
    if "battery_auto_shutdown" in data:
        db.set_setting("battery_auto_shutdown", bool(data["battery_auto_shutdown"]))
        _auto_shutdown_cancel(reset_only=True)
    if "capture_quality" in data and data["capture_quality"] in camera_engine.CAPTURE_PRESETS:
        db.set_setting("capture_quality", data["capture_quality"])
    if "capture_mode" in data and data["capture_mode"] in camera_engine.CAPTURE_MODES:
        db.set_setting("capture_mode", data["capture_mode"])
    if "github_repo" in data:
        db.set_setting("github_repo", str(data["github_repo"]).strip())
    cam.reload_settings()
    return jsonify({"ok": True, "settings": db.get_settings()})


# ---- Network / Wi-Fi / Hotspot API ----

@app.route("/api/network/status")
@login_required
def api_network_status():
    return jsonify(network_mgr.get_network_status())


@app.route("/api/wifi/scan")
@admin_required
def api_wifi_scan():
    try:
        return jsonify({"networks": network_mgr.scan_wifi_networks()})
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/wifi/connect", methods=["POST"])
@admin_required
def api_wifi_connect():
    data = request.get_json(silent=True) or {}
    ssid = data.get("ssid", "")
    password = data.get("password", "")
    try:
        res = network_mgr.connect_wifi(ssid, password)
        return jsonify(res)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 500


@app.route("/api/wifi/hotspot", methods=["POST"])
@admin_required
def api_wifi_hotspot():
    try:
        res = network_mgr.start_hotspot()
        return jsonify(res)
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500


# ---- Updates API ----

@app.route("/api/update/check")
@admin_required
def api_update_check():
    return jsonify(updater.check_for_update())


@app.route("/api/update/apply", methods=["POST"])
@admin_required
def api_update_apply():
    data = request.get_json(silent=True) or {}
    ref = str(data.get("ref") or "").strip()

    def _run_update():
        time.sleep(0.5)
        try:
            updater.apply_update(ref)
        except Exception:
            pass

    threading.Thread(target=_run_update, daemon=True).start()
    return jsonify({"ok": True, "message": "Update started. The service will restart shortly."})


# ---- System Power API ----

_POWER_COMMANDS = {
    "shutdown": [
        ["sudo", "-n", "/usr/sbin/shutdown", "-h", "now"],
        ["sudo", "-n", "/usr/bin/systemctl", "poweroff"],
        ["sudo", "-n", "/bin/systemctl", "poweroff"],
    ],
    "reboot": [
        ["sudo", "-n", "/usr/sbin/reboot"],
        ["sudo", "-n", "/usr/bin/systemctl", "reboot"],
        ["sudo", "-n", "/bin/systemctl", "reboot"],
    ],
}


def _find_allowed_power_command(action: str):
    """Return the first power command that sudo allows without a password, or None."""
    if not shutil.which("sudo"):
        return None
    for cmd in _POWER_COMMANDS[action]:
        try:
            probe = subprocess.run(
                ["sudo", "-n", "-l"] + cmd[2:], capture_output=True, text=True, timeout=5
            )
        except Exception:
            continue
        if probe.returncode == 0:
            return cmd
    return None


def _power_action(action: str, delay: float = 1.5) -> bool:
    """Run shutdown/reboot after a short delay. Returns False if sudo does not permit it."""
    cmd = _find_allowed_power_command(action)
    if cmd is None:
        log.error("%s requested but sudo does not permit it (run install.sh to refresh sudoers).", action)
        return False

    def _run() -> None:
        time.sleep(delay)
        try:
            cam.shutdown()
        except Exception:
            pass
        subprocess.run(["sync"], timeout=20, check=False)
        log.warning("Executing: %s", " ".join(cmd))
        subprocess.Popen(cmd)

    threading.Thread(target=_run, name=f"power-{action}", daemon=True).start()
    return True


@app.route("/api/system/shutdown", methods=["POST"])
@admin_required
def api_shutdown():
    if not _power_action("shutdown"):
        return jsonify({
            "error": "Shutdown is not permitted. Run 'sudo ./install.sh' once to refresh sudo permissions."
        }), 500
    return jsonify({
        "ok": True,
        "message": "Shutting down - safe to unplug when the green LED stops blinking.",
    })


@app.route("/api/system/reboot", methods=["POST"])
@admin_required
def api_reboot():
    if not _power_action("reboot"):
        return jsonify({
            "error": "Reboot is not permitted. Run 'sudo ./install.sh' once to refresh sudo permissions."
        }), 500
    return jsonify({"ok": True, "message": "Raspberry Pi is rebooting..."})


# ---- Optional low-battery safe shutdown (off by default, cancellable) ----

_auto_lock = threading.Lock()
_auto_state = {"pending": False, "deadline": 0.0, "suppressed": False, "low_count": 0}


def _auto_shutdown_status() -> dict:
    with _auto_lock:
        pending = _auto_state["pending"]
        left = max(0, int(round(_auto_state["deadline"] - time.time()))) if pending else 0
    return {"pending": pending, "seconds_left": left, "threshold_pct": config.BATTERY_SHUTDOWN_PCT}


def _auto_shutdown_cancel(reset_only: bool = False) -> None:
    with _auto_lock:
        _auto_state["pending"] = False
        _auto_state["low_count"] = 0
        if not reset_only:
            _auto_state["suppressed"] = True  # stay quiet until the battery recovers


@app.route("/api/system/auto-shutdown/cancel", methods=["POST"])
@login_required
def api_cancel_auto_shutdown():
    _auto_shutdown_cancel()
    return jsonify({"ok": True})


def _battery_guard_loop() -> None:
    while True:
        time.sleep(config.BATTERY_POLL_SEC)
        try:
            enabled = db.get_settings()["battery_auto_shutdown"]
            bat = health.get_battery_snapshot()
            pct = bat.get("percentage")
            discharging = (
                bat.get("available")
                and not bat.get("stale")
                and bat.get("state") == "on_battery"
                and bat.get("plugged") is not True
                and pct is not None
            )
            fire = False
            with _auto_lock:
                if bat.get("state") in ("charging", "full") or (
                    pct is not None and pct > config.BATTERY_SHUTDOWN_PCT + 3
                ):
                    _auto_state["suppressed"] = False
                if not enabled or not discharging or pct > config.BATTERY_SHUTDOWN_PCT:
                    _auto_state["pending"] = False
                    _auto_state["low_count"] = 0
                    continue
                if _auto_state["suppressed"]:
                    continue
                _auto_state["low_count"] += 1
                if _auto_state["low_count"] >= 2 and not _auto_state["pending"]:
                    _auto_state["pending"] = True
                    _auto_state["deadline"] = time.time() + config.BATTERY_SHUTDOWN_GRACE_SEC
                    log.warning("Battery at %s%%: safe shutdown in %ss unless cancelled.",
                                pct, config.BATTERY_SHUTDOWN_GRACE_SEC)
                if _auto_state["pending"] and time.time() >= _auto_state["deadline"]:
                    _auto_state["pending"] = False
                    fire = True
            if fire:
                _power_action("shutdown", delay=1.0)
        except Exception as exc:
            log.warning("Battery guard error: %s", exc)


def main() -> None:
    if os.environ.get("NOTIFY_SOCKET"):
        threading.Thread(target=_watchdog_loop, name="sd-watchdog", daemon=True).start()
    threading.Thread(target=_battery_guard_loop, name="battery-guard", daemon=True).start()
    _sd_notify("READY=1")
    try:
        from waitress import serve
        serve(app, host=config.HOST, port=config.PORT, threads=8, channel_timeout=60)
    except ImportError:
        app.run(host=config.HOST, port=config.PORT, threaded=True)


if __name__ == "__main__":
    main()
