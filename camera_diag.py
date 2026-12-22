#!/usr/bin/env python3
"""Camera field-of-view diagnostic.

Compares the live-stream configurations with the still configuration and reports, for each one,
the sensor mode that libcamera selected and the ScalerCrop actually applied (as a percentage of
the full pixel array). Also saves one JPEG per configuration so they can be compared by eye.

Usage (stop the service first, the camera can only be opened by one process):
    sudo systemctl stop smartscanner
    sudo -u "$SUDO_USER" ./venv/bin/python camera_diag.py     # or: ./venv/bin/python camera_diag.py
    sudo systemctl start smartscanner
"""
import os
import sys
import time

from picamera2 import Picamera2

OUT_DIR = os.path.expanduser("~/camera-diag")

CASES = [
    ("stream-360p", "video", (480, 360)),
    ("stream-480p", "video", (640, 480)),
    ("stream-720p", "video", (1280, 720)),
    ("still-5MP", "still", (2592, 1944)),
    ("still-10MP", "still", (3648, 2736)),
]


def pct(crop, full):
    try:
        w = 100.0 * crop[2] / full[0]
        h = 100.0 * crop[3] / full[1]
        return f"{w:5.1f}% x {h:5.1f}%"
    except Exception:
        return "n/a"


def main() -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    cam = Picamera2()
    full = tuple(cam.camera_properties.get("PixelArraySize", (0, 0)))
    print(f"Pixel array: {full}")
    try:
        mx = cam.camera_controls["ScalerCrop"][1]
        print(f"ScalerCrop max control: {tuple(mx)}")
    except Exception as exc:
        mx = None
        print(f"ScalerCrop max control: unavailable ({exc})")

    print("\nSensor modes:")
    for m in cam.sensor_modes:
        print(
            f"  size={m.get('size')} crop_limits={m.get('crop_limits')} "
            f"bit_depth={m.get('bit_depth')} fps={m.get('fps')}"
        )

    print("\nResults (ScalerCrop = area of the sensor actually used; 100% x 100% = full view):")
    for name, kind, size in CASES:
        for variant in ("default", "forced-full"):
            try:
                if kind == "video":
                    cfg = cam.create_video_configuration(main={"size": size, "format": "RGB888"})
                else:
                    cfg = cam.create_still_configuration(main={"size": size, "format": "RGB888"})
                cam.configure(cfg)
                if variant == "forced-full" and mx is not None:
                    cam.set_controls({"ScalerCrop": tuple(int(v) for v in mx)})
                cam.start()
                time.sleep(1.0)
                md = cam.capture_metadata()
                crop = md.get("ScalerCrop")
                mode = cam.camera_config.get("sensor", {}) if cam.camera_config else {}
                print(
                    f"  {name:12s} {variant:11s} sensor_mode={mode.get('output_size')} "
                    f"ScalerCrop={tuple(crop) if crop else None} "
                    f"view={pct(crop, full) if crop else 'n/a'}"
                )
                path = os.path.join(OUT_DIR, f"{name}-{variant}.jpg")
                cam.capture_file(path)
                cam.stop()
            except Exception as exc:
                print(f"  {name:12s} {variant:11s} FAILED: {exc}")
                try:
                    cam.stop()
                except Exception:
                    pass
    cam.close()
    print(f"\nSaved sample images to {OUT_DIR}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
