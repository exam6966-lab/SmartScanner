"""Handheld document scanning pipeline tuned for Pi Zero 2 W (512 MB RAM).

Stages: rotate -> detect A4 paper (downscaled) -> perspective warp -> illumination
normalisation (text-safe background estimate) -> adaptive levels -> light sharpen.
Large arrays are processed in horizontal strips so peak memory stays low.
"""

import gc
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np

import config

log = logging.getLogger("smartscanner.scan")

A4_RATIO = 297.0 / 210.0  # long side / short side
DETECT_LONG_SIDE = 640  # paper detection runs on a copy with this long side
ILLUM_LONG_SIDE = 400  # background (illumination) estimate resolution
JPEG_QUALITY = 90
STRIP_ROWS = 256
STRIP_OVERLAP = 4

NOTE_NOT_DETECTED = "Paper edges not detected - saved full frame."
NOTE_CLIPPED = "Paper touches the frame edge - move the camera back. Saved full frame."


@dataclass
class ScanResult:
    width: int
    height: int
    sharpness: float
    is_blurry: bool
    deskewed: bool
    crop_note: Optional[str] = None
    timings: Dict[str, float] = field(default_factory=dict)


# --------------------------------------------------------------------------
# Paper detection
# --------------------------------------------------------------------------

def _order_points(pts: np.ndarray) -> np.ndarray:
    rect = np.zeros((4, 2), dtype="float32")
    s = pts.sum(axis=1)
    rect[0] = pts[np.argmin(s)]  # top-left
    rect[2] = pts[np.argmax(s)]  # bottom-right
    diff = np.diff(pts, axis=1)
    rect[1] = pts[np.argmin(diff)]  # top-right
    rect[3] = pts[np.argmax(diff)]  # bottom-left
    return rect


def _quad_from_contour(cnt: np.ndarray) -> Optional[np.ndarray]:
    """Reduce a contour to 4 corners using its convex hull (robust to fingers and notches)."""
    hull = cv2.convexHull(cnt)
    hull_area = cv2.contourArea(hull)
    if hull_area <= 0:
        return None
    peri = cv2.arcLength(hull, True)
    for eps in (0.02, 0.03, 0.045, 0.06):
        approx = cv2.approxPolyDP(hull, eps * peri, True)
        if len(approx) == 4:
            return approx.reshape(4, 2).astype("float32")
    rect = cv2.minAreaRect(hull)
    rect_area = float(rect[1][0] * rect[1][1])
    if rect_area > 0 and hull_area / rect_area >= 0.88:
        return cv2.boxPoints(rect).astype("float32")
    return None


def _side_lengths(quad: np.ndarray) -> Tuple[float, float, float, float]:
    tl, tr, br, bl = quad
    return (
        float(np.linalg.norm(tr - tl)),
        float(np.linalg.norm(br - bl)),
        float(np.linalg.norm(bl - tl)),
        float(np.linalg.norm(br - tr)),
    )


def _evaluate_quad(quad: np.ndarray, w: int, h: int) -> Tuple[float, float, bool]:
    """Return (area_fraction, ratio_error_vs_A4, touches_frame_border)."""
    ordered = _order_points(quad)
    area = cv2.contourArea(ordered.reshape(-1, 1, 2))
    area_frac = area / float(w * h)
    top, bottom, left, right = _side_lengths(ordered)
    width = (top + bottom) / 2.0
    height = (left + right) / 2.0
    if min(width, height) < 1.0:
        return area_frac, 9.9, False
    ratio = max(width, height) / min(width, height)
    ratio_err = abs(ratio / A4_RATIO - 1.0)
    m = 2.0  # pixels on the 640px detection copy (about 8 px at full resolution)
    touches = bool(
        np.any(ordered[:, 0] <= m)
        or np.any(ordered[:, 0] >= (w - 1 - m))
        or np.any(ordered[:, 1] <= m)
        or np.any(ordered[:, 1] >= (h - 1 - m))
    )
    return area_frac, ratio_err, touches


def _candidate_masks(gray: np.ndarray) -> List[np.ndarray]:
    """Several independent edge/brightness maps; the paper is accepted if any of them finds it."""
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    masks: List[np.ndarray] = []

    close_k = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    for lo, hi in ((30, 90), (50, 150), (80, 220)):
        edges = cv2.Canny(blur, lo, hi)
        edges = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, close_k, iterations=2)
        masks.append(edges)

    _, bright = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    k7 = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 7))
    for m in (bright, cv2.bitwise_not(bright)):
        m = cv2.morphologyEx(m, cv2.MORPH_CLOSE, k7, iterations=2)
        m = cv2.morphologyEx(m, cv2.MORPH_OPEN, k7, iterations=1)
        masks.append(m)

    # Adaptive brightness split for uneven lighting (paper brighter than its surroundings)
    local = cv2.adaptiveThreshold(
        blur, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY, 51, -8
    )
    local = cv2.morphologyEx(local, cv2.MORPH_CLOSE, k7, iterations=3)
    masks.append(local)
    return masks


def detect_paper(img: np.ndarray) -> Tuple[Optional[np.ndarray], Optional[str]]:
    """Find the A4 sheet. Returns (4 corners in full-resolution coordinates | None, user note | None)."""
    h, w = img.shape[:2]
    scale = DETECT_LONG_SIDE / float(max(w, h))
    small_w = max(64, int(round(w * scale)))
    small_h = max(64, int(round(h * scale)))
    small = cv2.resize(img, (small_w, small_h), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small

    min_area = config.MIN_PAPER_AREA_PCT / 100.0
    tol = config.A4_RATIO_TOL
    best: Optional[Tuple[float, np.ndarray]] = None
    clipped_seen = False

    for mask in _candidate_masks(gray):
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        contours = sorted(contours, key=cv2.contourArea, reverse=True)[:5]
        for cnt in contours:
            if cv2.contourArea(cnt) < 0.5 * min_area * small_w * small_h:
                break
            quad = _quad_from_contour(cnt)
            if quad is None:
                continue
            area_frac, ratio_err, touches = _evaluate_quad(quad, small_w, small_h)
            if touches and 0.8 * min_area <= area_frac < 0.97 and ratio_err <= 2.0 * tol:
                clipped_seen = True
            if area_frac < min_area or area_frac > 0.995 or ratio_err > tol or touches:
                continue
            score = area_frac - 2.0 * ratio_err
            if best is None or score > best[0]:
                best = (score, quad)

    if best is not None:
        return _order_points(best[1] / scale), None
    return None, (NOTE_CLIPPED if clipped_seen else NOTE_NOT_DETECTED)


def _warp_to_a4(img: np.ndarray, quad: np.ndarray, margin_pct: float) -> np.ndarray:
    """Rectify the sheet to an exact A4 aspect ratio with a small safety margin around it."""
    top, bottom, left, right = _side_lengths(quad)
    w_est = max(top, bottom)
    h_est = max(left, right)
    portrait = h_est >= w_est
    long_side = int(round(max(w_est, h_est)))
    long_side = max(600, min(long_side, 4400))
    short_side = int(round(long_side / A4_RATIO))
    out_w, out_h = (short_side, long_side) if portrait else (long_side, short_side)
    m = int(round(margin_pct / 100.0 * out_w))
    dst = np.array(
        [[m, m], [m + out_w - 1, m], [m + out_w - 1, m + out_h - 1], [m, m + out_h - 1]],
        dtype="float32",
    )
    matrix = cv2.getPerspectiveTransform(quad.astype("float32"), dst)
    return cv2.warpPerspective(
        img,
        matrix,
        (out_w + 2 * m, out_h + 2 * m),
        flags=cv2.INTER_LINEAR,
        borderMode=cv2.BORDER_REPLICATE,
    )


# --------------------------------------------------------------------------
# Rotation / sharpness helpers
# --------------------------------------------------------------------------

def _rotate_image(img: np.ndarray, rotation: int) -> np.ndarray:
    rot = rotation % 360
    if rot == 90:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if rot == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    if rot == 270:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


def compute_sharpness(img: np.ndarray) -> float:
    h, w = img.shape[:2]
    scale = min(1.0, 640.0 / float(max(w, h)))
    small = cv2.resize(
        img,
        (max(64, int(w * scale)), max(64, int(h * scale))),
        interpolation=cv2.INTER_AREA,
    )
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if len(small.shape) == 3 else small
    return round(float(cv2.Laplacian(gray, cv2.CV_64F).var()), 1)


# --------------------------------------------------------------------------
# Illumination normalisation (text-safe)
# --------------------------------------------------------------------------

def _estimate_background(gray: np.ndarray) -> np.ndarray:
    """Full-size uint8 background map that is NOT influenced by dark text.

    Dark strokes are removed with a morphological closing on a small copy before smoothing,
    so letters are not bleached and no halos appear around large characters.
    """
    h, w = gray.shape[:2]
    s = ILLUM_LONG_SIDE / float(max(w, h))
    small = cv2.resize(
        gray, (max(32, int(round(w * s))), max(32, int(round(h * s)))), interpolation=cv2.INTER_AREA
    )
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (11, 11))
    closed = cv2.morphologyEx(small, cv2.MORPH_CLOSE, kernel)
    smooth = cv2.GaussianBlur(closed, (0, 0), sigmaX=4, sigmaY=4)

    # Floor the background so dark areas (desk, laptop edge) are not divided by a tiny value,
    # which would amplify sensor noise into visible grain.
    paper_level = float(np.percentile(smooth, 90))
    floor = max(50.0, 0.55 * paper_level)
    smooth = np.maximum(smooth, floor).astype(np.uint8)
    return cv2.resize(smooth, (w, h), interpolation=cv2.INTER_LINEAR)


def _levels_lut(norm: np.ndarray, gamma: float = 1.2) -> np.ndarray:
    """Per-image adaptive levels (percentile black/white points) plus a mild gamma, as a LUT."""
    sub = norm[::3, ::3]
    hist = np.bincount(sub.ravel(), minlength=256).astype(np.float64)
    cdf = np.cumsum(hist) / max(1.0, hist.sum())
    black = int(np.searchsorted(cdf, 0.008))
    white = int(np.searchsorted(cdf, 0.55))
    black = int(np.clip(black, 0, 140))
    white = int(np.clip(white, 200, 255))
    if white - black < 60:
        black = max(0, white - 60)
    x = (np.arange(256, dtype=np.float32) - black) / float(white - black)
    x = np.clip(x, 0.0, 1.0) ** gamma
    return np.clip(x * 255.0 + 0.5, 0, 255).astype(np.uint8)


def _sharpen(arr: np.ndarray, amount: float = 0.35, sigma: float = 1.0) -> np.ndarray:
    blur = cv2.GaussianBlur(arr, (0, 0), sigma)
    return cv2.addWeighted(arr, 1.0 + amount, blur, -amount, 0)


def _enhance_gray(gray: np.ndarray) -> Tuple[np.ndarray, np.ndarray]:
    """Return (final gray page, lut). Divides by the background, then stretches levels."""
    bg = _estimate_background(gray)
    norm = cv2.divide(gray, bg, scale=255)
    del bg
    lut = _levels_lut(norm)
    out = cv2.LUT(norm, lut)
    del norm
    return _sharpen(out), lut


def _enhance_color(img: np.ndarray, gray: np.ndarray) -> np.ndarray:
    """Remove shadows but keep colours: luminance-based gain applied strip by strip."""
    bg = _estimate_background(gray)
    norm = cv2.divide(gray, bg, scale=255)
    lut = _levels_lut(norm)
    del norm
    h = img.shape[0]
    out = np.empty_like(img)
    for y0 in range(0, h, STRIP_ROWS):
        y1 = min(h, y0 + STRIP_ROWS)
        a = max(0, y0 - STRIP_OVERLAP)
        b = min(h, y1 + STRIP_OVERLAP)
        strip = img[a:b].astype(np.float32)
        gain = 255.0 / np.maximum(bg[a:b], 1).astype(np.float32)
        strip *= gain[..., None]
        np.clip(strip, 0, 255, out=strip)
        strip = cv2.LUT(strip.astype(np.uint8), lut)
        strip = _sharpen(strip)
        out[y0:y1] = strip[y0 - a : (y0 - a) + (y1 - y0)]
    del bg
    return out


def _binarize(page_gray: np.ndarray) -> np.ndarray:
    """B&W from an already enhanced gray page; biased towards keeping thin strokes and diacritic dots."""
    otsu, _ = cv2.threshold(page_gray[::3, ::3], 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    thresh = float(min(205.0, max(110.0, otsu * 1.3)))
    _, out = cv2.threshold(page_gray, thresh, 255, cv2.THRESH_BINARY)
    return out


def make_thumbnail(img: np.ndarray, thumb_path: Path, width: int = 320) -> None:
    h, w = img.shape[:2]
    th = max(80, int(round(h * (width / float(w)))))
    thumb = cv2.resize(img, (width, th), interpolation=cv2.INTER_AREA)
    cv2.imwrite(str(thumb_path), thumb, [int(cv2.IMWRITE_JPEG_QUALITY), 78])


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def process_scan(
    src_path: Path,
    dst_path: Path,
    thumb_path: Path,
    mode: str = "enhanced",
    auto_crop: bool = True,
    rotation: int = 0,
    blur_threshold: float = 45.0,
) -> ScanResult:
    """Process a captured JPEG and save the final image plus thumbnail."""
    t_start = time.time()
    timings: Dict[str, float] = {}

    img = cv2.imread(str(src_path))
    if img is None:
        raise RuntimeError("Failed to read captured image.")
    img = _rotate_image(img, rotation)

    deskewed = False
    crop_note: Optional[str] = None
    if auto_crop:
        t0 = time.time()
        quad, crop_note = detect_paper(img)
        timings["detect_s"] = round(time.time() - t0, 2)
        if quad is not None:
            warped = _warp_to_a4(img, quad, config.PAPER_MARGIN_PCT)
            del img
            img = warped
            deskewed = True
            timings["warp_s"] = round(time.time() - t0 - timings["detect_s"], 2)

    sharpness = compute_sharpness(img)
    is_blurry = sharpness < blur_threshold

    t0 = time.time()
    if mode in ("enhanced", "bw", "enhanced_color"):
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        if mode == "enhanced_color":
            out = _enhance_color(img, gray)
        else:
            out, _ = _enhance_gray(gray)
            if mode == "bw":
                out = _binarize(out)
        del gray
    else:
        out = img
    timings["enhance_s"] = round(time.time() - t0, 2)

    h, w = out.shape[:2]
    cv2.imwrite(str(dst_path), out, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
    make_thumbnail(out, thumb_path)

    del img, out
    gc.collect()
    timings["total_s"] = round(time.time() - t_start, 2)
    log.info("scan processed: mode=%s deskewed=%s timings=%s", mode, deskewed, timings)
    return ScanResult(
        width=w,
        height=h,
        sharpness=sharpness,
        is_blurry=is_blurry,
        deskewed=deskewed,
        crop_note=crop_note,
        timings=timings,
    )


def rotate_saved_image(scan_path: Path, thumb_path: Path, clockwise: bool) -> Tuple[int, int]:
    """Rotate a saved scan by 90 degrees in place and rebuild its thumbnail."""
    img = cv2.imread(str(scan_path), cv2.IMREAD_UNCHANGED)
    if img is None:
        raise RuntimeError("Failed to read the image file.")
    code = cv2.ROTATE_90_CLOCKWISE if clockwise else cv2.ROTATE_90_COUNTERCLOCKWISE
    out = cv2.rotate(img, code)
    del img
    tmp = scan_path.with_name(scan_path.stem + ".rotating.jpg")
    if not cv2.imwrite(str(tmp), out, [int(cv2.IMWRITE_JPEG_QUALITY), 92]):
        raise RuntimeError("Failed to write the rotated image.")
    tmp.replace(scan_path)
    make_thumbnail(out, thumb_path)
    h, w = out.shape[:2]
    del out
    gc.collect()
    return w, h
