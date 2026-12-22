"""Single-producer camera manager for Arducam 64MP Hawkeye on Pi Zero 2 W.

Two device modes share one camera:

* Scanner - the live view and the capture come from ONE running camera configuration
  (same sensor mode, same field of view, same exposure and focus). The preview is a
  downscaled copy made by the ISP; a capture is a full-resolution frame of that same
  configuration, so what is framed in the preview is exactly what is saved.
* Camera  - surveillance view at 720p or 1080p with a modest frame rate to save heat
  and power. Photos (5MP / 8MP) switch briefly to still mode.

Video recording (H.264 via the hardware encoder, MP4 via ffmpeg) is manual in both modes.
"""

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

DEVICE_MODES = ("scanner", "camera")

# Camera (surveillance) presets. Lower frame rates keep heat and power down on the Pi Zero 2 W.
CAMERA_PRESETS: Dict[str, Dict[str, Any]] = {
    "720p": {
        "size": (1280, 720), "label": "720p", "jpeg_q": 65, "bitrate": 3_000_000,
        "preview_fps": config.CAM_720_PREVIEW_FPS, "record_fps": config.CAM_720_RECORD_FPS,
    },
    "1080p": {
        "size": (1920, 1080), "label": "1080p", "jpeg_q": 65, "bitrate": 5_000_000,
        "preview_fps": config.CAM_1080_PREVIEW_FPS, "record_fps": config.CAM_1080_RECORD_FPS,
    },
}

# Scanner live view: 4:3 downscaled copy of the capture configuration (same field of view).
SCANNER_VIEW: Dict[str, Any] = {
    "size": (config.SCANNER_PREVIEW_W, config.SCANNER_PREVIEW_H), "jpeg_q": 72, "bitrate": 4_000_000,
    "preview_fps": config.SCANNER_PREVIEW_FPS, "record_fps": config.SCANNER_RECORD_FPS,
}

# Capture presets (all 4:3). Camera-mode photos are limited to 5MP and 8MP.
CAPTURE_PRESETS: Dict[str, Dict[str, Any]] = {
    "5MP": {"size": (2592, 1944), "label": "5MP (Fast)"},
    "8MP": {"size": (3264, 2448), "label": "8MP (Good)"},
    "10MP": {"size": (3648, 2736), "label": "10MP (A4 Best)"},
    "12MP": {"size": (4000, 3000), "label": "12MP (High)"},
}
CAMERA_SNAP_QUALITIES = ("5MP", "8MP")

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


def yuv420_to_bgr(arr: np.ndarray, width: int, height: int) -> np.ndarray:
    """Convert a picamera2 YUV420 array (height*3/2 rows, stride columns) to a BGR image."""
    bgr = cv2.cvtColor(arr, cv2.COLOR_YUV2BGR_I420)
    return bgr[:height, :width]


def _frame_limits(fps: float) -> Tuple[int, int]:
    d = int(1_000_000 / max(1.0, float(fps)))
    return (d, d)


class CameraEngine:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._frame_cond = threading.Condition()
        self._latest_jpeg: Optional[bytes] = None
        self._frame_seq: int = 0

        self._picam: Optional[Any] = None
        self._has_af: bool = False
        self._lens_by_mode: Dict[str, Optional[float]] = {"scanner": None, "camera": None}
        self._last_lens_pos: Optional[float] = None

        self._state: str = "deep_idle"  # 'active' | 'motion_standby' | 'deep_idle'
        self._current_cam_mode: Optional[str] = None  # 'scan:<res>' | 'cam:<res>' | 'legacy' | 'standby' | None
        self._preview_stream: str = "main"
        self._preview_fmt: str = "YUV420"
        self._main_size: Tuple[int, int] = (0, 0)
        self._preview_size: Tuple[int, int] = (0, 0)
        self._sensor_fps: float = 0.0
        self._unified_ok: bool = bool(config.SCANNER_UNIFIED)
        self._manual_stopped: bool = False
        self._busy_capturing: bool = False
        self._last_error: Optional[str] = None

        settings = db.get_settings()
        self._device_mode: str = settings["device_mode"] if settings["device_mode"] in DEVICE_MODES else "scanner"
        self._camera_res: str = settings["camera_res"] if settings["camera_res"] in CAMERA_PRESETS else "720p"
        self._camera_snap: str = (
            settings["camera_snap_quality"] if settings["camera_snap_quality"] in CAMERA_SNAP_QUALITIES else "5MP"
        )
        self._scanner_res: str = (
            settings["capture_quality"] if settings["capture_quality"] in CAPTURE_PRESETS else "10MP"
        )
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
        self._fps_actual: float = 0.0

        # Recording state
        self._recording: bool = False
        self._rec_video: Optional[Dict[str, Any]] = None
        self._rec_started: float = 0.0
        self._rec_path: Optional[Path] = None

        try:
            n = db.fix_stale_videos()
            if n:
                log.warning("Marked %s unfinished recording(s) as incomplete.", n)
        except Exception as exc:
            log.debug("fix_stale_videos failed: %s", exc)

        self._running: bool = True
        self._worker = threading.Thread(target=self._loop, name="camera-engine", daemon=True)
        self._worker.start()

    # ---- Public control API ----

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            preset = self._run_preset()
            rec = None
            if self._recording and self._rec_video:
                rec = {
                    "id": self._rec_video["id"],
                    "name": self._rec_video["display_name"],
                    "seconds": round(time.time() - self._rec_started, 1),
                    "max_seconds": config.RECORD_MAX_MIN * 60,
                }
            return {
                "available": PICAMERA2_AVAILABLE,
                "state": self._state,
                "device_mode": self._device_mode,
                "manual_stopped": self._manual_stopped,
                "busy_capturing": self._busy_capturing,
                "scanner_resolution": self._scanner_res,
                "camera_resolution": self._camera_res,
                "effective_camera_resolution": self._effective_camera_res(),
                "camera_snap_quality": self._camera_snap,
                "camera_resolutions": list(CAMERA_PRESETS.keys()),
                "preview_size": list(preset["size"]),
                "target_fps": round(self._target_preview_fps(), 1),
                "fps": round(self._fps_actual, 1),
                "unified_capture": bool(self._unified_ok),
                "recording": rec,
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
            if self._recording and not enabled:
                pass  # harmless: the state machine never sleeps while recording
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
            if self._recording:
                raise RuntimeError("Stop the recording first.")
            self._manual_stopped = True
            self._prev_y = None
            self._motion_streak = 0
            self._standby_since = time.time()
            self._state = "motion_standby" if self._motion_wake_enabled else "deep_idle"
            return self._state

    def set_device_mode(self, mode: str) -> Dict[str, Any]:
        if mode not in DEVICE_MODES:
            raise ValueError("Unsupported mode. Allowed: scanner, camera.")
        with self._lock:
            if self._recording:
                raise RuntimeError("Stop the recording before switching mode.")
            if self._busy_capturing:
                raise RuntimeError("Camera is busy. Please wait a moment.")
            if mode != self._device_mode:
                self._device_mode = mode
                self._safe_stop_camera()  # next frame reconfigures for the new mode
                self._prev_y = None
            self._manual_stopped = False
            self._last_activity_ts = time.time()
            self._last_motion_ts = time.time()
            self._state = "active"
        db.set_setting("device_mode", mode)
        return self.get_status()

    def set_camera_resolution(self, res: str) -> str:
        if res not in CAMERA_PRESETS:
            raise ValueError("Unsupported camera resolution. Allowed: " + ", ".join(CAMERA_PRESETS))
        with self._lock:
            if self._recording:
                raise RuntimeError("Stop the recording before changing the resolution.")
            self._camera_res = res
            self._last_activity_ts = time.time()
        db.set_setting("camera_res", res)
        return res

    def set_camera_snapshot_quality(self, quality: str) -> str:
        if quality not in CAMERA_SNAP_QUALITIES:
            raise ValueError("Camera photos support 5MP or 8MP only.")
        with self._lock:
            self._camera_snap = quality
        db.set_setting("camera_snap_quality", quality)
        return quality

    def set_scanner_resolution(self, quality: str) -> str:
        """Live view and capture share this resolution, so changing it reconfigures the camera."""
        if quality not in CAPTURE_PRESETS:
            raise ValueError("Unsupported scanner resolution. Allowed: 5MP, 8MP, 10MP, 12MP.")
        with self._lock:
            if quality != self._scanner_res:
                if self._recording:
                    raise RuntimeError("Stop the recording before changing the resolution.")
                self._scanner_res = quality
                if self._device_mode == "scanner":
                    self._safe_stop_camera()
            self._last_activity_ts = time.time()
        db.set_setting("capture_quality", quality)
        return quality

    # Backwards-compatible name used by older clients: maps to the camera resolution.
    def set_stream_quality(self, quality: str) -> str:
        return self.set_camera_resolution(quality)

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
                self._lens_by_mode[self._device_mode] = None
                self._ensure_run_config()
                lens = self._autofocus_cycle_locked()
                return {"ok": lens is not None, "lens_position": round(lens, 2) if lens is not None else None}
            finally:
                self._busy_capturing = False

    # ---- Capture: scanner ----

    def _check_storage(self) -> None:
        disk = health.get_disk_status()
        settings = db.get_settings()
        if not disk["can_save"]:
            if settings["auto_prune"]:
                self._prune_oldest_images(5)
                disk = health.get_disk_status()
            if not disk["can_save"]:
                raise RuntimeError(
                    f"Storage almost full ({disk['used_pct']}% used, {disk['free_gb']} GB free). "
                    "Please delete old items before capturing new ones."
                )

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
            raise ValueError("Unsupported scan mode. Allowed: original, enhanced, enhanced_color, bw.")
        if self._device_mode != "scanner":
            raise ValueError("Switch to Scanner mode to scan documents.")

        self._check_storage()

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

        with self._lock:
            if self._busy_capturing:
                raise RuntimeError("Camera is busy. Please wait a moment.")
            if self._recording:
                raise RuntimeError("Stop the recording before scanning.")
            self._busy_capturing = True
            self._last_activity_ts = time.time()
            self._last_motion_ts = time.time()
            prev_state = self._state
            rotation = self._rotation
            tmp_path: Optional[Path] = None
            t_begin = time.time()
            try:
                if effective_quality != self._scanner_res:
                    self.set_scanner_resolution(effective_quality)

                if self._unified_ok:
                    try:
                        tmp_path, t_af, t_settle, t_shot = self._grab_scanner_frame_locked(t_begin)
                    except Exception as exc:
                        # Out of CMA/RAM or driver refusal: fall back once to the old path for this session.
                        log.error("Unified scanner capture failed (%s); using still-mode capture.", exc)
                        self._unified_ok = False
                        self._safe_stop_camera()
                        tmp_path = None
                if tmp_path is None:
                    tmp_path, t_af, t_settle, t_shot = self._capture_via_still_mode_locked(
                        CAPTURE_PRESETS[effective_quality]["size"], t_begin, scanner_controls=True
                    )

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

                saved = db.insert_image(self._image_meta(
                    seq, names, res, effective_quality, mode, size_bytes, rotation, username
                ))
                notices = [n for n in (fallback_note, res.crop_note) if n]
                if notices:
                    saved["notice"] = " ".join(notices)
                self._last_error = None
                self._prev_y = None
                self._state = "active" if not self._manual_stopped else prev_state
                t_end = time.time()
                log.info(
                    "scan timing %s: af=%.2fs settle=%.2fs shot=%.2fs process=%.2fs total=%.2fs unified=%s",
                    names["display_name"], t_af - t_begin, t_settle - t_af, t_shot - t_settle,
                    t_end - t_shot, t_end - t_begin, self._unified_ok,
                )
                return saved
            except Exception as exc:
                self._last_error = str(exc)
                self._safe_stop_camera()
                raise
            finally:
                self._discard(tmp_path)
                self._busy_capturing = False
                gc.collect()

    def _image_meta(self, seq: int, names: Dict[str, str], res: Any, quality: str, mode: str,
                    size_bytes: int, rotation: int, username: str) -> Dict[str, Any]:
        thr = health.get_throttled()
        return {
            "id": seq,
            "filename": names["filename"],
            "display_name": names["display_name"],
            "thumb_filename": names["thumb_filename"],
            "width": res.width,
            "height": res.height,
            "resolution_label": quality,
            "mode": mode,
            "size_bytes": size_bytes,
            "sharpness": res.sharpness,
            "is_blurry": res.is_blurry,
            "deskewed": res.deskewed,
            "rotation": rotation,
            "captured_by": username,
            "captured_at": db.utc_now_iso(),
            "time_synced": health.is_time_synced(),
            "temp_c": health.get_cpu_temp_c(),
            "throttled": thr.get("raw"),
        }

    @staticmethod
    def _discard(path: Optional[Path]) -> None:
        if path is not None and path.exists():
            try:
                path.unlink()
            except OSError:
                pass

    def _grab_scanner_frame_locked(self, t_begin: float) -> Tuple[Path, float, float, float]:
        """Capture a full-resolution frame from the SAME configuration that feeds the live view."""
        self._ensure_run_config()
        lens = self._autofocus_cycle_locked()
        t_af = time.time()
        time.sleep(0.12)  # let a frame or two pass with the lens locked
        for _ in range(2):
            req = self._picam.capture_request()
            req.release()
        t_settle = time.time()

        req = self._picam.capture_request()
        try:
            arr = req.make_array("main")
        finally:
            req.release()
        w, h = self._main_size
        bgr = yuv420_to_bgr(arr, w, h) if self._preview_fmt == "YUV420" else arr
        del arr
        with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
            tmp_path = Path(tf.name)
        cv2.imwrite(str(tmp_path), bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
        del bgr
        _ = lens
        return tmp_path, t_af, t_settle, time.time()

    def _capture_via_still_mode_locked(
        self, target_size: Tuple[int, int], t_begin: float, scanner_controls: bool
    ) -> Tuple[Path, float, float, float]:
        """Stop the live view, take one still at the requested size, and leave the camera stopped."""
        self._ensure_picam_open()
        self._safe_stop_camera()
        mode_key = "scanner" if scanner_controls else "camera"
        lens = self._lens_by_mode.get(mode_key)
        t_af = time.time()

        still_cfg = self._picam.create_still_configuration(main={"size": target_size, "format": "RGB888"})
        self._picam.configure(still_cfg)
        ctrl: Dict[str, Any] = self._full_fov_controls()
        if scanner_controls:
            ctrl["ExposureValue"] = float(config.EXPOSURE_BIAS_EV)
            if config.STILL_SHORT_EXPOSURE and libcamera_controls is not None:
                try:
                    ctrl["AeExposureMode"] = libcamera_controls.AeExposureModeEnum.Short
                except Exception:
                    pass
        self._set_controls_safe(ctrl)
        self._picam.start()
        if self._has_af:
            try:
                if lens is None:
                    self._picam.autofocus_cycle()
                    md = self._picam.capture_metadata()
                    if md.get("LensPosition") is not None:
                        lens = float(md["LensPosition"])
                        self._lens_by_mode[mode_key] = lens
                if lens is not None:
                    self._set_controls_safe({"AfMode": 0, "LensPosition": float(lens)})
            except Exception:
                pass
        t_af = time.time()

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
        return tmp_path, t_af, t_settle, time.time()

    # ---- Capture: camera-mode photo ----

    def capture_snapshot(self, quality: Optional[str], username: str) -> Dict[str, Any]:
        """Camera-mode photo (5MP / 8MP). While recording it saves the current video frame instead."""
        if self._device_mode != "camera":
            raise ValueError("Switch to Camera mode to take surveillance photos.")
        quality = quality or self._camera_snap
        if quality not in CAMERA_SNAP_QUALITIES:
            raise ValueError("Camera photos support 5MP or 8MP only.")
        self._check_storage()
        if not PICAMERA2_AVAILABLE:
            raise RuntimeError("Camera hardware is not available.")

        with self._lock:
            if self._busy_capturing:
                raise RuntimeError("Camera is busy. Please wait a moment.")
            self._busy_capturing = True
            self._last_activity_ts = time.time()
            rotation = self._rotation
            prev_state = self._state
            tmp_path: Optional[Path] = None
            t_begin = time.time()
            try:
                label = quality
                if self._recording:
                    bgr, _ = self._read_preview()
                    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tf:
                        tmp_path = Path(tf.name)
                    cv2.imwrite(str(tmp_path), bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
                    label = self._effective_camera_res()
                else:
                    tmp_path, _, _, _ = self._capture_via_still_mode_locked(
                        CAPTURE_PRESETS[quality]["size"], t_begin, scanner_controls=False
                    )
                seq = db.reserve_next_image_id()
                names = db.image_names(label, seq)
                config.ensure_dirs()
                dst_path = config.SCANS_DIR / names["filename"]
                thumb_path = config.THUMBS_DIR / names["thumb_filename"]
                res = scanner_proc.process_scan(
                    src_path=tmp_path, dst_path=dst_path, thumb_path=thumb_path, mode="original",
                    auto_crop=False, rotation=rotation, blur_threshold=config.BLUR_THRESHOLD,
                )
                saved = db.insert_image(self._image_meta(
                    seq, names, res, label, "camera", dst_path.stat().st_size, rotation, username
                ))
                self._last_error = None
                self._state = "active" if not self._manual_stopped else prev_state
                return saved
            except Exception as exc:
                self._last_error = str(exc)
                self._safe_stop_camera()
                raise
            finally:
                self._discard(tmp_path)
                self._busy_capturing = False
                gc.collect()

    # ---- Video recording (manual, both modes) ----

    def start_recording(self, username: str) -> Dict[str, Any]:
        if not PICAMERA2_AVAILABLE:
            raise RuntimeError("Camera hardware is not available.")
        self._check_storage()
        with self._lock:
            if self._recording:
                raise RuntimeError("Already recording.")
            if self._busy_capturing:
                raise RuntimeError("Camera is busy. Please wait a moment.")
            try:
                from picamera2.encoders import H264Encoder
                from picamera2.outputs import FfmpegOutput
            except Exception as exc:
                raise RuntimeError(f"Video encoder is not available: {exc}")

            self._manual_stopped = False
            self._state = "active"
            self._last_activity_ts = time.time()
            self._ensure_run_config()
            preset = self._run_preset()
            w, h = self._preview_size
            rec_fps = float(preset["record_fps"])

            bgr, _ = self._read_preview()
            video = db.reserve_video({
                "width": w, "height": h, "fps": rec_fps,
                "resolution_label": self._record_label(),
                "source_mode": self._device_mode,
                "recorded_by": username,
                "recorded_at": db.utc_now_iso(),
                "time_synced": health.is_time_synced(),
                "temp_c": health.get_cpu_temp_c(),
            })
            config.ensure_dirs()
            path = config.VIDEOS_DIR / video["filename"]
            try:
                thumb = cv2.resize(bgr, (320, max(1, int(320 * h / w))), interpolation=cv2.INTER_AREA)
                cv2.imwrite(str(config.THUMBS_DIR / video["thumb_filename"]), thumb,
                            [int(cv2.IMWRITE_JPEG_QUALITY), 70])
            except Exception:
                pass

            try:
                self._set_controls_safe({"FrameDurationLimits": _frame_limits(rec_fps)})
                self._sensor_fps = rec_fps
                encoder = H264Encoder(bitrate=int(preset["bitrate"]), repeat=True)
                output = FfmpegOutput(str(path), audio=False)
                self._picam.start_encoder(encoder, output, name=self._preview_stream)
            except Exception as exc:
                db.finish_video(video["id"], 0, 0, "failed")
                self._discard(path)
                self._set_controls_safe({"FrameDurationLimits": _frame_limits(self._target_preview_fps())})
                msg = str(exc)
                if "ffmpeg" in msg.lower() or isinstance(exc, FileNotFoundError):
                    msg = "ffmpeg is not installed. Install it with: sudo apt install -y ffmpeg"
                raise RuntimeError(f"Could not start recording: {msg}")

            self._recording = True
            self._rec_video = video
            self._rec_started = time.time()
            self._rec_path = path
            log.info("Recording started: %s (%sx%s @ %s fps)", video["display_name"], w, h, rec_fps)
            return {"id": video["id"], "name": video["display_name"]}

    def stop_recording(self, reason: str = "") -> Optional[Dict[str, Any]]:
        with self._lock:
            return self._stop_recording_locked(reason)

    def _stop_recording_locked(self, reason: str = "") -> Optional[Dict[str, Any]]:
        if not self._recording:
            return None
        video = self._rec_video
        path = self._rec_path
        duration = time.time() - self._rec_started
        self._recording = False
        self._rec_video = None
        self._rec_path = None
        try:
            self._picam.stop_encoder()
        except Exception as exc:
            log.warning("stop_encoder failed: %s", exc)
        try:
            self._set_controls_safe({"FrameDurationLimits": _frame_limits(self._target_preview_fps())})
            self._sensor_fps = self._target_preview_fps()
        except Exception:
            pass
        size = path.stat().st_size if path is not None and path.exists() else 0
        status = "ready" if size > 0 else "failed"
        saved = db.finish_video(video["id"], size, duration, status) if video else None
        log.info("Recording stopped (%s): %s, %.1fs, %s bytes", reason or "user", video and video["display_name"],
                 duration, size)
        self._last_activity_ts = time.time()
        return saved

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
            try:
                self._stop_recording_locked("shutdown")  # finalize the MP4 so it stays playable
            except Exception:
                pass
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
        if self._recording:
            self._stop_recording_locked("camera stopped")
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
        """ScalerCrop covering the whole sensor so every configuration shares one field of view."""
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
        if not ctrl or self._picam is None:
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

    def _effective_camera_res(self) -> str:
        return "720p" if self._thermal_throttled else self._camera_res

    def _run_preset(self) -> Dict[str, Any]:
        if self._device_mode == "camera":
            return CAMERA_PRESETS[self._effective_camera_res()]
        return SCANNER_VIEW

    def _record_label(self) -> str:
        return self._effective_camera_res() if self._device_mode == "camera" else "scan"

    def _target_preview_fps(self) -> float:
        base = float(self._run_preset()["preview_fps"])
        if self._recording:
            base = min(base, float(config.RECORD_PREVIEW_FPS))
        if self._thermal_throttled:
            base = max(2.0, base / 2.0)
        return base

    def _run_config_tag(self) -> str:
        if self._device_mode == "camera":
            return f"cam:{self._effective_camera_res()}"
        if self._unified_ok:
            return f"scan:{self._scanner_res}"
        return "legacy"

    def _ensure_run_config(self) -> None:
        """Make sure the camera runs the configuration for the current device mode."""
        tag = self._run_config_tag()
        if self._current_cam_mode == tag:
            return
        if self._recording:
            return  # never reconfigure under an active recording
        self._ensure_picam_open()
        self._safe_stop_camera()
        fps = self._target_preview_fps()
        controls = {"FrameDurationLimits": _frame_limits(fps)}

        if self._device_mode == "camera":
            p = CAMERA_PRESETS[self._effective_camera_res()]
            cfg = self._picam.create_video_configuration(
                main={"size": p["size"], "format": "YUV420"}, buffer_count=4, controls=controls
            )
            self._preview_stream, self._preview_fmt = "main", "YUV420"
        elif self._unified_ok:
            size = CAPTURE_PRESETS[self._scanner_res]["size"]
            cfg = self._picam.create_video_configuration(
                main={"size": size, "format": "YUV420"},
                lores={"size": SCANNER_VIEW["size"], "format": "YUV420"},
                buffer_count=2,
                controls=controls,
            )
            self._preview_stream, self._preview_fmt = "lores", "YUV420"
        else:
            cfg = self._picam.create_video_configuration(
                main={"size": (640, 480), "format": "RGB888"}, controls=controls
            )
            self._preview_stream, self._preview_fmt = "main", "BGR"

        self._picam.configure(cfg)
        applied = self._picam.camera_config or cfg
        self._main_size = tuple(applied["main"]["size"])
        stream_cfg = applied.get(self._preview_stream) or applied["main"]
        self._preview_size = tuple(stream_cfg["size"])

        ctrl: Dict[str, Any] = dict(self._full_fov_controls())
        if self._device_mode == "scanner" and self._unified_ok:
            # Same exposure behaviour for the live view and the capture
            ctrl["ExposureValue"] = float(config.EXPOSURE_BIAS_EV)
            if config.STILL_SHORT_EXPOSURE and libcamera_controls is not None:
                try:
                    ctrl["AeExposureMode"] = libcamera_controls.AeExposureModeEnum.Short
                except Exception:
                    pass
        self._set_controls_safe(ctrl)
        self._picam.start()
        self._current_cam_mode = tag
        self._sensor_fps = fps

        if self._has_af:
            lens = self._lens_by_mode.get(self._device_mode)
            if lens is not None:
                self._set_controls_safe({"AfMode": 0, "LensPosition": float(lens)})
            else:
                self._autofocus_cycle_locked()

    def _autofocus_cycle_locked(self) -> Optional[float]:
        """One-shot autofocus on the running configuration, then hold the lens position."""
        if not self._has_af or self._picam is None:
            return None
        try:
            self._picam.autofocus_cycle()
            md = self._picam.capture_metadata()
            lens = md.get("LensPosition")
            if lens is not None:
                self._last_lens_pos = float(lens)
                self._lens_by_mode[self._device_mode] = float(lens)
            if self._lens_by_mode.get(self._device_mode) is not None:
                self._set_controls_safe({"AfMode": 0, "LensPosition": float(self._lens_by_mode[self._device_mode])})
        except Exception as exc:
            log.debug("Autofocus cycle failed: %s", exc)
        return self._lens_by_mode.get(self._device_mode)

    def _read_preview(self) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        """Return (BGR frame, grayscale Y plane or None) of the running preview stream."""
        req = self._picam.capture_request()
        try:
            arr = req.make_array(self._preview_stream)
        finally:
            req.release()
        w, h = self._preview_size
        if self._preview_fmt == "YUV420":
            y = arr[:h, :w]
            return yuv420_to_bgr(arr, w, h), y
        return arr, None

    def _update_thermal_guard(self) -> None:
        temp_c = health.get_cpu_temp_c()
        if temp_c is None:
            return
        with self._lock:
            if not self._thermal_throttled and temp_c >= config.TEMP_CRIT_C:
                self._thermal_throttled = True
            elif self._thermal_throttled and temp_c <= config.TEMP_RECOVER_C:
                self._thermal_throttled = False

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
        fps_window_start = time.time()
        fps_window_frames = 0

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
                rotation = self._rotation
                timeout_sec = self._sleep_timeout_sec
                sensitivity = self._motion_sensitivity
                manual_stopped = self._manual_stopped
                recording = self._recording

                # Recording guards: time limit and storage
                if recording:
                    if time.time() - self._rec_started >= config.RECORD_MAX_MIN * 60:
                        self._stop_recording_locked("time limit")
                        recording = False
                    elif not health.get_disk_status()["can_save"]:
                        self._last_error = "Recording stopped: storage almost full."
                        self._stop_recording_locked("storage full")
                        recording = False

            try:
                if state == "deep_idle" and not recording:
                    with self._lock:
                        if self._current_cam_mode is not None:
                            self._safe_stop_camera()
                    self._fps_actual = 0.0
                    time.sleep(0.3)
                    continue

                if state == "motion_standby" and not recording:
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
                    self._fps_actual = 0.0
                    interval = 1.0 / max(0.5, config.MOTION_POLL_FPS)
                    rem = interval - (time.time() - t0)
                    if rem > 0:
                        time.sleep(rem)
                    continue

                # state == 'active' (or recording, which keeps the camera awake)
                t0 = time.time()
                with self._lock:
                    if self._busy_capturing or (self._state != "active" and not self._recording):
                        continue
                    self._ensure_run_config()
                    target_fps = self._target_preview_fps()
                    preset = self._run_preset()
                    bgr, y_plane = self._read_preview()
                min_dt = 1.0 / float(target_fps)

                if rotation % 360 != 0:
                    bgr = _rotate_frame(bgr, rotation)

                # Periodic cheap motion check drives the auto-sleep timer
                motion_check_counter += 1
                if motion_check_counter >= max(1, int(target_fps)):
                    motion_check_counter = 0
                    src = y_plane if y_plane is not None else cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
                    tiny_g = cv2.resize(src, (160, 120), interpolation=cv2.INTER_AREA)
                    if self._check_motion_gray(tiny_g, sensitivity):
                        with self._lock:
                            self._last_motion_ts = time.time()

                ok, enc = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(preset["jpeg_q"])])
                if ok:
                    jpg = enc.tobytes()
                    with self._frame_cond:
                        self._latest_jpeg = jpg
                        self._frame_seq += 1
                        self._frame_cond.notify_all()

                fps_window_frames += 1
                t_now = time.time()
                if t_now - fps_window_start >= 3.0:
                    self._fps_actual = fps_window_frames / (t_now - fps_window_start)
                    fps_window_start = t_now
                    fps_window_frames = 0

                # Auto-enter motion standby after inactivity timeout (never while recording)
                with self._lock:
                    idle_for = time.time() - max(self._last_motion_ts, self._last_activity_ts)
                    if not self._recording and not manual_stopped and idle_for >= timeout_sec:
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
                    log.error("Camera loop error: %s", exc)
                    self._safe_stop_camera()
                time.sleep(1.0)
