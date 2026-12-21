"""Single-producer camera manager for Arducam 64MP Hawkeye on Pi Zero 2 W."""

import gc
import logging
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, Generator, Optional, Tuple

import cv2
import numpy as np

import config
import db
import health
import scanner_proc

try:
    from picamera2 import Picamera2
    PICAMERA2_AVAILABLE = True
except Exception:
    Picamera2 = None
    PICAMERA2_AVAILABLE = False

try:
    from libcamera import controls as libcamera_controls
except Exception:
    libcamera_controls = None

log = logging.getLogger("smartscanner.camera")

# Stream quality presets. Preview and capture share the same 4:3 full-sensor field of view,
# so what is framed in the preview is what the final image contains. 720p is 16:9 and crops the view.
STREAM_PRESETS: Dict[str, Dict[str, Any]] = {
    "360p": {"size": (480, 360), "fps": 8, "jpeg_q": 65, "label": "360p (Low, 4:3)", "full_fov": True},
    "480p": {"size": (640, 480), "fps": 12, "jpeg_q": 70, "label": "480p (Balanced, 4:3)", "full_fov": True},
    "720p": {"size": (1280, 720), "fps": 10, "jpeg_q": 72, "label": "720p (HD, crops view)", "full_fov": False},
}

# Capture presets strictly limited to 5MP, 8MP, 10MP, and 12MP (all 4:3)
CAPTURE_PRESETS: Dict[str, Dict[str, Any]] = {
    "5MP": {"size": (2592, 1944), "label": "5MP (Fast)"},
    "8MP": {"size": (3264, 2448), "label": "8MP (Good)"},
    "10MP": {"size": (3648, 2736), "label": "10MP (A4 Best)"},
    "12MP": {"size": (4000, 3000), "label": "12MP (High)"},
}

# Motion wake sensitivity levels (pixel-difference threshold; lower = more sensitive)
MOTION_LEVELS: Dict[str, int] = {"low": 30, "medium": 18, "high": 10}

CAPTURE_MODES = ("original", "enhanced", "enhanced_color", "bw")


def _rotate_frame(frame: np.ndarray, rotation: int) -> np.ndarray:
    rot = rotation % 360
    if rot == 90:
        return cv2.rotate(frame, cv2.ROTATE_90_CLOCKWISE)
    if rot == 180:
        return cv2.rotate(frame, cv2.ROTATE_180)
    if rot == 270:
        return cv2.rotate(frame, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return frame


class CameraEngine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._frame_cond = threading.Condition()
        self._latest_jpeg: Optional[bytes] = None
        self._frame_seq: int = 0

        self._picam: Optional[Any] = None
        self._has_af: bool = False
        self._last_lens_pos: Optional[float] = None

        self._state: str = "deep_idle"  # 'active' | 'motion_standby' | 'deep_idle'
        self._current_cam_mode: Optional[str] = None  # 'stream:<q>' | 'standby' | None
        self._manual_stopped: bool = False
        self._busy_capturing: bool = False
        self._last_error: Optional[str] = None

        settings = db.get_settings()
        q = settings["stream_quality"]
        self._stream_quality: str = q if q in STREAM_PRESETS else "480p"
        self._rotation: int = settings["rotation"] % 360
        self._sleep_timeout_sec: int = max(30, settings["sleep_timeout_sec"])
        self._motion_wake_enabled: bool = bool(settings["motion_wake_enabled"])
        self._motion_sensitivity: int = max(5, min(60, settings["motion_sensitivity"]))

        self._thermal_throttled: bool = False
        self._active_viewers: int = 0
        self._last_motion_ts: float = time.time()
        self._last_activity_ts: float = time.time()
        self._last_seen_ts: float = time.time()
        self._prev_y: Optional[np.ndarray] = None
        self._motion_streak: int = 0
        self._standby_since: float = 0.0

        self._running: bool = True
        self._worker = threading.Thread(target=self._loop, name="camera-engine", daemon=True)
        self._worker.start()

    # ---- Public control API ----

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "available": PICAMERA2_AVAILABLE,
                "state": self._state,
                "manual_stopped": self._manual_stopped,
                "busy_capturing": self._busy_capturing,
                "stream_quality": self._stream_quality,
                "effective_stream_quality": "360p" if self._thermal_throttled else self._stream_quality,
                "thermal_throttled": self._thermal_throttled,
                "rotation": self._rotation,
                "active_viewers": self._active_viewers,
                "has_autofocus": self._has_af,
                "last_lens_pos": round(self._last_lens_pos, 2) if self._last_lens_pos is not None else None,
                "sleep_timeout_sec": self._sleep_timeout_sec,
                "motion_wake_enabled": self._motion_wake_enabled,
                "motion_sensitivity": self._motion_sensitivity,
                "motion_level": self._motion_level(),
                "last_motion_ago_sec": round(max(0.0, time.time() - self._last_motion_ts), 1),
                "last_error": self._last_error,
            }

    def reload_settings(self) -> None:
        s = db.get_settings()
        with self._lock:
            self._sleep_timeout_sec = max(30, s["sleep_timeout_sec"])
            self._motion_sensitivity = max(5, min(60, s["motion_sensitivity"]))
            if s["stream_quality"] in STREAM_PRESETS:
                self._stream_quality = s["stream_quality"]
            self._rotation = s["rotation"] % 360
            self._set_motion_wake_locked(bool(s["motion_wake_enabled"]))

    def _motion_level(self) -> str:
        if self._motion_sensitivity <= 12:
            return "high"
        if self._motion_sensitivity <= 24:
            return "medium"
        return "low"

    def _set_motion_wake_locked(self, enabled: bool) -> None:
        """Apply the Motion Wake switch immediately, even while the stream is stopped."""
        changed = enabled != self._motion_wake_enabled
        self._motion_wake_enabled = enabled
        if self._state in ("motion_standby", "deep_idle"):
            target = "motion_standby" if enabled else "deep_idle"
            if target != self._state or changed:
                self._state = target
                self._prev_y = None
                self._motion_streak = 0
                self._standby_since = time.time()

    def set_motion_wake(self, enabled: bool, level: Optional[str] = None) -> Dict[str, Any]:
        """Explicit Motion Wake control. Off -> Deep Idle (camera fully stopped); On -> Motion Standby."""
        if level is not None and level not in MOTION_LEVELS:
            raise ValueError("Unsupported sensitivity. Allowed: low, medium, high.")
        with self._lock:
            if level is not None:
                self._motion_sensitivity = MOTION_LEVELS[level]
            self._set_motion_wake_locked(bool(enabled))
        db.set_setting("motion_wake_enabled", bool(enabled))
        if level is not None:
            db.set_setting("motion_sensitivity", MOTION_LEVELS[level])
        return self.get_status()

    def start_stream(self) -> None:
        with self._lock:
            self._manual_stopped = False
            self._last_activity_ts = time.time()
            self._last_motion_ts = time.time()
            self._motion_streak = 0
            self._state = "active"
            self._last_error = None

    def stop_stream(self) -> str:
        """Stop live streaming and enter the state chosen by the Motion Wake switch."""
        with self._lock:
            self._manual_stopped = True
            self._prev_y = None
            self._motion_streak = 0
            self._standby_since = time.time()
            self._state = "motion_standby" if self._motion_wake_enabled else "deep_idle"
            return self._state

    def set_stream_quality(self, quality: str) -> str:
        if quality not in STREAM_PRESETS:
            raise ValueError("Unsupported stream quality.")
        with self._lock:
            self._stream_quality = quality
            self._last_activity_ts = time.time()
        db.set_setting("stream_quality", quality)
        return quality

    def rotate_next(self) -> int:
        with self._lock:
            self._rotation = (self._rotation + 90) % 360
            rot = self._rotation
        db.set_setting("rotation", rot)
        return rot

    def refocus(self) -> Dict[str, Any]:
        with self._lock:
            if not PICAMERA2_AVAILABLE:
                raise RuntimeError("Camera hardware is not available.")
            if self._busy_capturing:
                raise RuntimeError("Camera is busy capturing.")
            self._busy_capturing = True
            self._last_activity_ts = time.time()
            try:
                lens = self._run_fast_af_locked()
                return {"ok": lens is not None, "lens_position": round(lens, 2) if lens is not None else None}
            finally:
                self._busy_capturing = False

    def capture_scan(
        self,
        quality: str,
        mode: str,
        auto_crop: bool,
        username: str,
    ) -> Dict[str, Any]:
        if quality not in CAPTURE_PRESETS:
            raise ValueError("Unsupported capture quality. Allowed: 5MP, 8MP, 10MP, 12MP.")
        if mode not in CAPTURE_MODES:
            raise ValueError("Unsupported scan mode. Allowed: original, enhanced, bw.")

        # Storage policy check
        disk = health.get_disk_status()
        settings = db.get_settings()
        if not disk["can_save"]:
            if settings["auto_prune"]:
                self._prune_oldest_images(5)
                disk = health.get_disk_status()
            if not disk["can_save"]:
                raise RuntimeError(
                    f"Storage almost full ({disk['used_pct']}% used, {disk['free_gb']} GB free). "
                    "Please delete old scans before capturing new ones."
                )

        # Memory guard for 12MP (proven safe at >= 140MB free)
        effective_quality = quality
        fallback_note = None
        if quality == "12MP":
            avail_mb = health.get_mem_available_mb()
            if avail_mb < config.MIN_MEM_MB_12MP:
                effective_quality = "10MP"
                fallback_note = (
                    f"Low free RAM ({avail_mb} MB < {config.MIN_MEM_MB_12MP} MB): "
                    "captured at 10MP safely."
                )

        if not PICAMERA2_AVAILABLE:
            raise RuntimeError("Camera hardware is not available.")

        target_size = CAPTURE_PRESETS[effective_quality]["size"]

        with self._lock:
            if self._busy_capturing:
                raise RuntimeError("Camera is busy. Please wait a moment.")
            self._busy_capturing = True
            self._last_activity_ts = time.time()
            self._last_motion_ts = time.time()
            prev_state = self._state
            rotation = self._rotation
            tmp_path = None
            t_begin = time.time()
            try:
                # 1) Fast AF-lock in the current 4:3 full-FOV stream mode (about 0.6 s)
                lens = self._run_fast_af_locked()
                t_af = time.time()

                # 2) Switch to the requested still resolution with locked focus
                self._ensure_picam_open()
                if self._current_cam_mode is not None:
                    self._picam.stop()
                    self._current_cam_mode = None

                still_cfg = self._picam.create_still_configuration(
                    main={"size": target_size, "format": "RGB888"}
                )
                self._picam.configure(still_cfg)
                ctrl: Dict[str, Any] = self._full_fov_controls()
                ctrl["ExposureValue"] = float(config.EXPOSURE_BIAS_EV)
                if config.STILL_SHORT_EXPOSURE and libcamera_controls is not None:
                    try:
                        ctrl["AeExposureMode"] = libcamera_controls.AeExposureModeEnum.Short
                    except Exception:
                        pass
                if self._has_af and lens is not None:
                    ctrl["AfMode"] = 0
                    ctrl["LensPosition"] = float(lens)
                self._set_controls_safe(ctrl)
                self._picam.start()

                # Let lens, auto-exposure and white balance converge before the real shot
                time.sleep(config.AF_SETTLE_SEC)
                for _ in range(max(0, config.AE_SETTLE_FRAMES)):
                    try:
                        self._picam.capture_metadata()
                    except Exception:
                        break
                t_settle = time.time()

                with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
                    tmp_path = Path(tf.name)
                self._picam.capture_file(str(tmp_path))
                self._picam.stop()
                self._current_cam_mode = None
                t_shot = time.time()

                # 3) Save using the strictly monotonic global sequence number (clock-independent)
                seq = db.reserve_next_image_id()
                names = db.image_names(effective_quality, seq)
                config.ensure_dirs()
                dst_path = config.SCANS_DIR / names["filename"]
                thumb_path = config.THUMBS_DIR / names["thumb_filename"]

                res = scanner_proc.process_scan(
                    src_path=tmp_path,
                    dst_path=dst_path,
                    thumb_path=thumb_path,
                    mode=mode,
                    auto_crop=auto_crop,
                    rotation=rotation,
                    blur_threshold=config.BLUR_THRESHOLD,
                )
                size_bytes = dst_path.stat().st_size

                temp_c = health.get_cpu_temp_c()
                thr = health.get_throttled()
                meta = {
                    "id": seq,
                    "filename": names["filename"],
                    "display_name": names["display_name"],
                    "thumb_filename": names["thumb_filename"],
                    "width": res.width,
                    "height": res.height,
                    "resolution_label": effective_quality,
                    "mode": mode,
                    "size_bytes": size_bytes,
                    "sharpness": res.sharpness,
                    "is_blurry": res.is_blurry,
                    "deskewed": res.deskewed,
                    "rotation": rotation,
                    "captured_by": username,
                    "captured_at": db.utc_now_iso(),
                    "time_synced": health.is_time_synced(),
                    "temp_c": temp_c,
                    "throttled": thr.get("raw"),
                }
                saved = db.insert_image(meta)
                notices = [n for n in (fallback_note, res.crop_note) if n]
                if notices:
                    saved["notice"] = " ".join(notices)
                self._last_error = None
                self._prev_y = None
                # Wake into active mode if user was not manually stopped
                if not self._manual_stopped:
                    self._state = "active"
                else:
                    self._state = prev_state
                t_end = time.time()
                log.info(
                    "capture timing %s: af=%.2fs settle=%.2fs shot=%.2fs process=%.2fs total=%.2fs",
                    names["display_name"],
                    t_af - t_begin,
                    t_settle - t_af,
                    t_shot - t_settle,
                    t_end - t_shot,
                    t_end - t_begin,
                )
                return saved
            except Exception as exc:
                self._last_error = str(exc)
                self._safe_stop_camera()
                raise
            finally:
                if tmp_path is not None and tmp_path.exists():
                    try:
                        tmp_path.unlink()
                    except OSError:
                        pass
                self._busy_capturing = False
                gc.collect()

    def mjpeg_generator(self) -> Generator[bytes, None, None]:
        """Yield shared MJPEG frames from the single camera producer."""
        with self._lock:
            self._active_viewers += 1
            if not self._manual_stopped and self._state != "active":
                self._state = "active"
                self._last_activity_ts = time.time()
        last_seq = -1
        try:
            while self._running:
                with self._lock:
                    state = self._state
                if state != "active":
                    time.sleep(0.25)
                    continue
                with self._frame_cond:
                    if self._frame_seq == last_seq:
                        self._frame_cond.wait(timeout=1.0)
                    if self._frame_seq != last_seq and self._latest_jpeg is not None:
                        frame = self._latest_jpeg
                        last_seq = self._frame_seq
                    else:
                        frame = None
                if frame is not None:
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        + f"Content-Length: {len(frame)}\r\n\r\n".encode("ascii")
                        + frame
                        + b"\r\n"
                    )
        finally:
            with self._lock:
                self._active_viewers = max(0, self._active_viewers - 1)

    def shutdown(self) -> None:
        self._running = False
        with self._lock:
            self._safe_close_camera()

    # ---- Internal camera helpers ----

    def _prune_oldest_images(self, count: int) -> None:
        oldest = db.get_oldest_images(count)
        if not oldest:
            return
        ids = [i["id"] for i in oldest]
        deleted = db.delete_images_by_ids(ids)
        for item in deleted:
            for p in (config.SCANS_DIR / item["filename"], config.THUMBS_DIR / item["thumb_filename"]):
                try:
                    if p.exists():
                        p.unlink()
                except OSError:
                    pass

    def _ensure_picam_open(self) -> None:
        if self._picam is not None:
            return
        self._picam = Picamera2()
        self._has_af = "AfMode" in self._picam.camera_controls

    def _safe_stop_camera(self) -> None:
        if self._picam is not None and self._current_cam_mode is not None:
            try:
                self._picam.stop()
            except Exception:
                pass
        self._current_cam_mode = None

    def _safe_close_camera(self) -> None:
        self._safe_stop_camera()
        if self._picam is not None:
            try:
                self._picam.close()
            except Exception:
                pass
            self._picam = None

    def _full_fov_controls(self) -> Dict[str, Any]:
        """ScalerCrop covering the whole sensor so preview and still share one field of view."""
        try:
            mx = self._picam.camera_controls["ScalerCrop"][1]
            return {"ScalerCrop": tuple(int(v) for v in mx)}
        except Exception:
            pass
        try:
            pw, ph = self._picam.camera_properties["PixelArraySize"]
            return {"ScalerCrop": (0, 0, int(pw), int(ph))}
        except Exception:
            return {}

    def _set_controls_safe(self, ctrl: Dict[str, Any]) -> None:
        """Apply controls together; if the batch is rejected, apply them one by one."""
        if not ctrl:
            return
        try:
            self._picam.set_controls(ctrl)
            return
        except Exception:
            pass
        for key, val in ctrl.items():
            try:
                self._picam.set_controls({key: val})
            except Exception:
                log.debug("Control %s was rejected by the camera.", key)

    def _run_fast_af_locked(self) -> Optional[float]:
        """Run one-shot autofocus in a small 4:3 full-FOV mode (about 0.6 s) and return the lens position."""
        self._ensure_picam_open()
        if not self._has_af:
            return None
        if self._current_cam_mode is None or not self._current_cam_mode.startswith("stream:"):
            self._safe_stop_camera()
            preset = STREAM_PRESETS["480p"]
            cfg = self._picam.create_video_configuration(
                main={"size": preset["size"], "format": "RGB888"}
            )
            self._picam.configure(cfg)
            self._set_controls_safe(self._full_fov_controls())
            self._picam.start()
            self._current_cam_mode = "stream:480p"
            time.sleep(0.2)
        try:
            self._picam.autofocus_cycle()
            md = self._picam.capture_metadata()
            lens = md.get("LensPosition")
            if lens is not None:
                self._last_lens_pos = float(lens)
            return self._last_lens_pos
        except Exception:
            return self._last_lens_pos

    def _update_thermal_guard(self) -> None:
        temp_c = health.get_cpu_temp_c()
        if temp_c is None:
            return
        with self._lock:
            if not self._thermal_throttled and temp_c >= config.TEMP_CRIT_C:
                self._thermal_throttled = True
            elif self._thermal_throttled and temp_c <= config.TEMP_RECOVER_C:
                self._thermal_throttled = False

    def _ensure_stream_mode(self, quality: str) -> None:
        target_tag = f"stream:{quality}"
        if self._current_cam_mode == target_tag:
            return
        preset = STREAM_PRESETS[quality]
        self._ensure_picam_open()
        self._safe_stop_camera()
        cfg = self._picam.create_video_configuration(
            main={"size": preset["size"], "format": "RGB888"}
        )
        self._picam.configure(cfg)
        ctrl: Dict[str, Any] = {}
        if preset.get("full_fov"):
            ctrl.update(self._full_fov_controls())
        if self._has_af and self._last_lens_pos is not None:
            ctrl["AfMode"] = 0
            ctrl["LensPosition"] = float(self._last_lens_pos)
        self._set_controls_safe(ctrl)
        self._picam.start()
        self._current_cam_mode = target_tag

    def _ensure_standby_mode(self) -> None:
        if self._current_cam_mode == "standby":
            return
        self._ensure_picam_open()
        self._safe_stop_camera()
        # Explicit low-power motion standby: tiny 320x240 YUV420 Y-plane only
        cfg = self._picam.create_video_configuration(
            main={"size": (320, 240), "format": "YUV420"}
        )
        self._picam.configure(cfg)
        self._picam.start()
        self._current_cam_mode = "standby"
        self._prev_y = None
        time.sleep(0.2)

    def _check_motion_gray(self, gray_small: np.ndarray, sensitivity: int) -> bool:
        """True when a meaningful part of the frame changed (ignores global lighting changes)."""
        gray_small = cv2.GaussianBlur(gray_small, (5, 5), 0)
        prev = self._prev_y
        self._prev_y = gray_small.copy()
        if prev is None or prev.shape != gray_small.shape:
            return False
        diff = cv2.absdiff(gray_small, prev)
        changed_ratio = float(np.mean(diff > sensitivity))
        mean_shift = abs(float(gray_small.mean()) - float(prev.mean()))
        if changed_ratio > 0.5 and mean_shift > 6.0:
            return False  # uniform brightness jump (lamp, cloud), not movement
        needed = min(0.06, max(0.012, 0.025 * sensitivity / 18.0))
        return changed_ratio > needed

    def _loop(self) -> None:
        last_thermal_check = 0.0
        last_seen_persist = 0.0
        motion_check_counter = 0

        while self._running:
            if not PICAMERA2_AVAILABLE:
                time.sleep(1.0)
                continue

            now = time.time()
            if now - last_thermal_check >= 5.0:
                self._update_thermal_guard()
                last_thermal_check = now
            if now - last_seen_persist >= 30.0:
                try:
                    db.set_setting("last_seen_iso", db.utc_now_iso())
                except Exception:
                    pass
                last_seen_persist = now

            with self._lock:
                if self._busy_capturing:
                    time.sleep(0.05)
                    continue
                state = self._state
                quality = "360p" if self._thermal_throttled else self._stream_quality
                rotation = self._rotation
                timeout_sec = self._sleep_timeout_sec
                sensitivity = self._motion_sensitivity
                manual_stopped = self._manual_stopped

            try:
                if state == "deep_idle":
                    with self._lock:
                        if self._current_cam_mode is not None:
                            self._safe_stop_camera()
                    time.sleep(0.3)
                    continue

                if state == "motion_standby":
                    t0 = time.time()
                    with self._lock:
                        if self._busy_capturing or self._state != "motion_standby":
                            continue
                        self._ensure_standby_mode()
                        buf = self._picam.capture_array("main")
                    # Instant Y-plane grayscale extraction (zero color conversion cost)
                    y_plane = buf[:240, :320]
                    moving = self._check_motion_gray(y_plane, sensitivity)
                    with self._lock:
                        if self._state == "motion_standby":
                            now2 = time.time()
                            in_cooldown = (now2 - self._standby_since) < config.MOTION_COOLDOWN_SEC
                            if moving and not in_cooldown:
                                self._motion_streak += 1
                                self._last_motion_ts = now2
                            else:
                                self._motion_streak = 0
                            # Wake only after several consecutive moving frames (avoids false wake-ups)
                            if (
                                self._motion_wake_enabled
                                and self._motion_streak >= config.MOTION_WAKE_FRAMES
                            ):
                                self._last_activity_ts = now2
                                self._manual_stopped = False
                                self._motion_streak = 0
                                self._state = "active"
                                self._prev_y = None
                    interval = 1.0 / max(0.5, config.MOTION_POLL_FPS)
                    rem = interval - (time.time() - t0)
                    if rem > 0:
                        time.sleep(rem)
                    continue

                # state == 'active'
                preset = STREAM_PRESETS[quality]
                target_fps = 6 if self._thermal_throttled else preset["fps"]
                min_dt = 1.0 / float(target_fps)
                t0 = time.time()
                with self._lock:
                    if self._busy_capturing or self._state != "active":
                        continue
                    self._ensure_stream_mode(quality)
                    arr = self._picam.capture_array("main")

                if rotation % 360 != 0:
                    arr = _rotate_frame(arr, rotation)

                # Periodic cheap motion check while active to drive auto-sleep timer
                motion_check_counter += 1
                if motion_check_counter >= max(1, target_fps):
                    motion_check_counter = 0
                    tiny = cv2.resize(arr, (160, 120), interpolation=cv2.INTER_AREA)
                    tiny_g = cv2.cvtColor(tiny, cv2.COLOR_RGB2GRAY)
                    if self._check_motion_gray(tiny_g, sensitivity):
                        with self._lock:
                            self._last_motion_ts = time.time()

                ok, enc = cv2.imencode(".jpg", arr, [int(cv2.IMWRITE_JPEG_QUALITY), preset["jpeg_q"]])
                if ok:
                    jpg = enc.tobytes()
                    with self._frame_cond:
                        self._latest_jpeg = jpg
                        self._frame_seq += 1
                        self._frame_cond.notify_all()

                # Auto-enter motion standby after inactivity timeout
                with self._lock:
                    idle_for = time.time() - max(self._last_motion_ts, self._last_activity_ts)
                    if not manual_stopped and idle_for >= timeout_sec:
                        self._prev_y = None
                        self._motion_streak = 0
                        self._standby_since = time.time()
                        self._state = "motion_standby" if self._motion_wake_enabled else "deep_idle"

                rem = min_dt - (time.time() - t0)
                if rem > 0:
                    time.sleep(rem)
            except Exception as exc:
                with self._lock:
                    self._last_error = str(exc)
                    self._safe_stop_camera()
                time.sleep(1.0)
