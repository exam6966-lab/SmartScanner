"""SQLite persistence layer for users, settings, and monotonic scan ordering."""

import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from werkzeug.security import check_password_hash, generate_password_hash

import config

_db_lock = threading.Lock()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _connect() -> sqlite3.Connection:
    config.ensure_dirs()
    conn = sqlite3.connect(str(config.DB_PATH), timeout=15, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db() -> None:
    with _db_lock:
        conn = _connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN ('admin', 'user')),
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_login TEXT
                );

                CREATE TABLE IF NOT EXISTS images (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    thumb_filename TEXT NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    resolution_label TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sharpness REAL NOT NULL DEFAULT 0,
                    is_blurry INTEGER NOT NULL DEFAULT 0,
                    deskewed INTEGER NOT NULL DEFAULT 0,
                    rotation INTEGER NOT NULL DEFAULT 0,
                    captured_by TEXT NOT NULL,
                    captured_at TEXT NOT NULL,
                    time_synced INTEGER NOT NULL DEFAULT 1,
                    temp_c REAL,
                    throttled TEXT
                );

                CREATE TABLE IF NOT EXISTS videos (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    filename TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL,
                    thumb_filename TEXT,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    fps REAL,
                    resolution_label TEXT NOT NULL,
                    source_mode TEXT NOT NULL,
                    duration_sec REAL NOT NULL DEFAULT 0,
                    size_bytes INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'recording',
                    recorded_by TEXT NOT NULL,
                    recorded_at TEXT NOT NULL,
                    time_synced INTEGER NOT NULL DEFAULT 1,
                    temp_c REAL
                );

                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            # Additive column migrations
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(images)").fetchall()}
            if "rev" not in cols:
                conn.execute("ALTER TABLE images ADD COLUMN rev INTEGER NOT NULL DEFAULT 0")

            # Ensure initial admin user exists
            cur = conn.execute("SELECT COUNT(*) AS cnt FROM users")
            if cur.fetchone()["cnt"] == 0:
                conn.execute(
                    """
                    INSERT INTO users (username, password_hash, role, must_change_password, created_at)
                    VALUES (?, ?, 'admin', 1, ?)
                    """,
                    (
                        config.DEFAULT_ADMIN_USER,
                        generate_password_hash(config.DEFAULT_ADMIN_PASS),
                        utc_now_iso(),
                    ),
                )

            defaults = {
                "stream_quality": config.DEFAULT_STREAM_QUALITY,
                "device_mode": config.DEFAULT_DEVICE_MODE,
                "camera_res": config.DEFAULT_CAMERA_RES,
                "camera_snap_quality": config.DEFAULT_CAMERA_SNAP,
                "capture_quality": config.DEFAULT_CAPTURE_QUALITY,
                "capture_mode": config.DEFAULT_CAPTURE_MODE,
                "auto_crop": "1" if config.DEFAULT_AUTO_CROP else "0",
                "rotation": str(config.DEFAULT_ROTATION),
                "sleep_timeout_sec": str(config.SLEEP_TIMEOUT_SEC),
                "motion_wake_enabled": "1" if config.MOTION_WAKE_ENABLED else "0",
                "motion_sensitivity": str(config.MOTION_SENSITIVITY),
                "auto_prune": "1" if config.AUTO_PRUNE_DEFAULT else "0",
                "battery_auto_shutdown": "0",
                "github_repo": config.GITHUB_REPO,
                "last_seen_iso": utc_now_iso(),
            }
            for k, v in defaults.items():
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                    (k, v),
                )
            # One-time v1.1 migration: Motion Wake is now Off by default (explicit user choice)
            done = conn.execute(
                "SELECT 1 FROM settings WHERE key = 'migrated_motion_wake_off'"
            ).fetchone()
            if not done:
                conn.execute(
                    "INSERT INTO settings (key, value) VALUES ('motion_wake_enabled', '0') "
                    "ON CONFLICT(key) DO UPDATE SET value='0'"
                )
                conn.execute(
                    "INSERT OR IGNORE INTO settings (key, value) VALUES ('migrated_motion_wake_off', '1')"
                )
            conn.commit()
        finally:
            conn.close()


# ---- Settings ----

def get_settings() -> Dict[str, Any]:
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT key, value FROM settings").fetchall()
            raw = {r["key"]: r["value"] for r in rows}
        finally:
            conn.close()

    return {
        "stream_quality": raw.get("stream_quality", config.DEFAULT_STREAM_QUALITY),
        "device_mode": raw.get("device_mode", config.DEFAULT_DEVICE_MODE),
        "camera_res": raw.get("camera_res", config.DEFAULT_CAMERA_RES),
        "camera_snap_quality": raw.get("camera_snap_quality", config.DEFAULT_CAMERA_SNAP),
        "capture_quality": raw.get("capture_quality", config.DEFAULT_CAPTURE_QUALITY),
        "capture_mode": raw.get("capture_mode", config.DEFAULT_CAPTURE_MODE),
        "auto_crop": raw.get("auto_crop", "1") == "1",
        "rotation": int(raw.get("rotation", "0") or 0),
        "sleep_timeout_sec": int(raw.get("sleep_timeout_sec", str(config.SLEEP_TIMEOUT_SEC)) or 180),
        "motion_wake_enabled": raw.get("motion_wake_enabled", "0") == "1",
        "motion_sensitivity": int(raw.get("motion_sensitivity", str(config.MOTION_SENSITIVITY)) or 18),
        "auto_prune": raw.get("auto_prune", "0") == "1",
        "battery_auto_shutdown": raw.get("battery_auto_shutdown", "0") == "1",
        "github_repo": raw.get("github_repo", config.GITHUB_REPO),
        "last_seen_iso": raw.get("last_seen_iso", utc_now_iso()),
    }


def set_setting(key: str, value: Any) -> None:
    if isinstance(value, bool):
        stored = "1" if value else "0"
    else:
        stored = str(value)
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, stored),
            )
            conn.commit()
        finally:
            conn.close()


# ---- Users ----

def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    username = (username or "").strip()
    if not username or not password:
        return None
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT id, username, password_hash, role, must_change_password "
                "FROM users WHERE username = ?",
                (username,),
            ).fetchone()
            if not row or not check_password_hash(row["password_hash"], password):
                return None
            conn.execute(
                "UPDATE users SET last_login = ? WHERE id = ?",
                (utc_now_iso(), row["id"]),
            )
            conn.commit()
            return {
                "id": row["id"],
                "username": row["username"],
                "role": row["role"],
                "must_change_password": bool(row["must_change_password"]),
            }
        finally:
            conn.close()


def get_user_by_id(user_id: int) -> Optional[Dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT id, username, role, must_change_password, created_at, last_login "
                "FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            if not row:
                return None
            return {
                "id": row["id"],
                "username": row["username"],
                "role": row["role"],
                "must_change_password": bool(row["must_change_password"]),
                "created_at": row["created_at"],
                "last_login": row["last_login"],
            }
        finally:
            conn.close()


def list_users() -> List[Dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT id, username, role, must_change_password, created_at, last_login "
                "FROM users ORDER BY id ASC"
            ).fetchall()
            return [
                {
                    "id": r["id"],
                    "username": r["username"],
                    "role": r["role"],
                    "must_change_password": bool(r["must_change_password"]),
                    "created_at": r["created_at"],
                    "last_login": r["last_login"],
                }
                for r in rows
            ]
        finally:
            conn.close()


def create_user(username: str, password: str, role: str = "user") -> Dict[str, Any]:
    username = (username or "").strip()
    if len(username) < 2 or len(username) > 32:
        raise ValueError("Username must be between 2 and 32 characters.")
    if not all(c.isalnum() or c in ("_", "-", ".") for c in username):
        raise ValueError("Username may only contain letters, numbers, '.', '-', and '_'.")
    if len(password or "") < 4:
        raise ValueError("Password must be at least 4 characters.")
    if role not in ("admin", "user"):
        raise ValueError("Invalid role.")

    with _db_lock:
        conn = _connect()
        try:
            cnt = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()["cnt"]
            if cnt >= config.MAX_USERS:
                raise ValueError(f"Maximum limit of {config.MAX_USERS} users reached.")
            try:
                cur = conn.execute(
                    """
                    INSERT INTO users (username, password_hash, role, must_change_password, created_at)
                    VALUES (?, ?, ?, 0, ?)
                    """,
                    (username, generate_password_hash(password), role, utc_now_iso()),
                )
                conn.commit()
                new_id = cur.lastrowid
            except sqlite3.IntegrityError:
                raise ValueError("Username already exists.")
            return {
                "id": new_id,
                "username": username,
                "role": role,
                "must_change_password": False,
            }
        finally:
            conn.close()


def change_password(user_id: int, new_password: str) -> None:
    if len(new_password or "") < 4:
        raise ValueError("Password must be at least 4 characters.")
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?",
                (generate_password_hash(new_password), user_id),
            )
            conn.commit()
        finally:
            conn.close()


def verify_user_password(user_id: int, current_password: str) -> bool:
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT password_hash FROM users WHERE id = ?", (user_id,)
            ).fetchone()
            return bool(row and check_password_hash(row["password_hash"], current_password))
        finally:
            conn.close()


def delete_user(user_id: int) -> None:
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT id, role FROM users WHERE id = ?", (user_id,)).fetchone()
            if not row:
                raise ValueError("User not found.")
            if row["role"] == "admin":
                admins = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin'"
                ).fetchone()["cnt"]
                if admins <= 1:
                    raise ValueError("Cannot delete the last admin account.")
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            conn.commit()
        finally:
            conn.close()


# ---- Images (strictly monotonic seq_id ordering) ----

def image_names(quality: str, seq: int) -> Dict[str, str]:
    """Build display/file names as '<quality>-IMG-<seq>' (e.g. 5MP-IMG-1)."""
    base = f"{quality}-IMG-{seq}"
    return {
        "display_name": base,
        "filename": f"{base}.jpg",
        "thumb_filename": f"{base}-thumb.jpg",
    }


def reserve_next_image_id() -> int:
    """Reserve the next monotonic ID from SQLite sqlite_sequence (one global counter across all resolutions)."""
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'images'"
            ).fetchone()
            if row and row["seq"] is not None:
                return int(row["seq"]) + 1
            return 1
        finally:
            conn.close()


def insert_image(meta: Dict[str, Any]) -> Dict[str, Any]:
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute(
                """
                INSERT INTO images (
                    id, filename, display_name, thumb_filename, width, height,
                    resolution_label, mode, size_bytes, sharpness, is_blurry,
                    deskewed, rotation, captured_by, captured_at, time_synced,
                    temp_c, throttled
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    meta.get("id"),
                    meta["filename"],
                    meta["display_name"],
                    meta["thumb_filename"],
                    meta["width"],
                    meta["height"],
                    meta["resolution_label"],
                    meta["mode"],
                    meta["size_bytes"],
                    meta["sharpness"],
                    1 if meta["is_blurry"] else 0,
                    1 if meta["deskewed"] else 0,
                    meta["rotation"],
                    meta["captured_by"],
                    meta["captured_at"],
                    1 if meta["time_synced"] else 0,
                    meta.get("temp_c"),
                    meta.get("throttled"),
                ),
            )
            conn.commit()
            seq_id = int(cur.lastrowid)
            # Guarantee display_name and filename stay synchronized with seq_id
            result = dict(meta)
            result["id"] = seq_id
            result["rev"] = 0
            return result
        finally:
            conn.close()


def update_image_files(image_id: int, display_name: str, filename: str, thumb_filename: str) -> None:
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE images SET display_name = ?, filename = ?, thumb_filename = ? WHERE id = ?",
                (display_name, filename, thumb_filename, image_id),
            )
            conn.commit()
        finally:
            conn.close()


def update_image_after_edit(image_id: int, width: int, height: int, size_bytes: int) -> Optional[Dict[str, Any]]:
    """Record new dimensions after an in-place edit (rotation) and bump the cache revision."""
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE images SET width = ?, height = ?, size_bytes = ?, rev = rev + 1 WHERE id = ?",
                (width, height, size_bytes, image_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
            return _row_to_image(row) if row else None
        finally:
            conn.close()


def list_images(limit: int = 500) -> List[Dict[str, Any]]:
    """Return newest scans first using monotonic SQLite id (immune to wrong clock)."""
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM images ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
            return [_row_to_image(r) for r in rows]
        finally:
            conn.close()


def get_image(image_id: int) -> Optional[Dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
            return _row_to_image(row) if row else None
        finally:
            conn.close()


def delete_images_by_ids(image_ids: List[int]) -> List[Dict[str, Any]]:
    if not image_ids:
        return []
    placeholders = ",".join("?" for _ in image_ids)
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                f"SELECT * FROM images WHERE id IN ({placeholders})", image_ids
            ).fetchall()
            deleted = [_row_to_image(r) for r in rows]
            if deleted:
                conn.execute(
                    f"DELETE FROM images WHERE id IN ({placeholders})", image_ids
                )
                conn.commit()
            return deleted
        finally:
            conn.close()


def get_oldest_images(count: int) -> List[Dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(
                "SELECT * FROM images ORDER BY id ASC LIMIT ?", (count,)
            ).fetchall()
            return [_row_to_image(r) for r in rows]
        finally:
            conn.close()


def _row_to_image(r: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": int(r["id"]),
        "filename": r["filename"],
        "display_name": r["display_name"],
        "thumb_filename": r["thumb_filename"],
        "width": int(r["width"]),
        "height": int(r["height"]),
        "resolution_label": r["resolution_label"],
        "mode": r["mode"],
        "size_bytes": int(r["size_bytes"]),
        "sharpness": float(r["sharpness"]),
        "is_blurry": bool(r["is_blurry"]),
        "deskewed": bool(r["deskewed"]),
        "rotation": int(r["rotation"]),
        "captured_by": r["captured_by"],
        "captured_at": r["captured_at"],
        "time_synced": bool(r["time_synced"]),
        "temp_c": r["temp_c"],
        "throttled": r["throttled"],
        "rev": int(r["rev"]) if "rev" in r.keys() else 0,
    }


# ---- Videos ----

def _row_to_video(r: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": int(r["id"]),
        "filename": r["filename"],
        "display_name": r["display_name"],
        "thumb_filename": r["thumb_filename"],
        "width": int(r["width"]),
        "height": int(r["height"]),
        "fps": r["fps"],
        "resolution_label": r["resolution_label"],
        "source_mode": r["source_mode"],
        "duration_sec": float(r["duration_sec"] or 0),
        "size_bytes": int(r["size_bytes"] or 0),
        "status": r["status"],
        "recorded_by": r["recorded_by"],
        "recorded_at": r["recorded_at"],
        "time_synced": bool(r["time_synced"]),
        "temp_c": r["temp_c"],
    }


def reserve_video(meta: Dict[str, Any]) -> Dict[str, Any]:
    """Create the row for a recording that is starting; the file name embeds the row id."""
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute(
                """
                INSERT INTO videos (filename, display_name, width, height, fps, resolution_label,
                    source_mode, status, recorded_by, recorded_at, time_synced, temp_c)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'recording', ?, ?, ?, ?)
                """,
                (
                    "pending-%s" % time.time_ns(), "pending", meta["width"], meta["height"], meta.get("fps"),
                    meta["resolution_label"], meta["source_mode"], meta["recorded_by"],
                    meta["recorded_at"], 1 if meta.get("time_synced", True) else 0, meta.get("temp_c"),
                ),
            )
            vid = int(cur.lastrowid)
            display = f"{meta['resolution_label']}-VID-{vid}"
            conn.execute(
                "UPDATE videos SET filename = ?, display_name = ?, thumb_filename = ? WHERE id = ?",
                (display + ".mp4", display, display + ".jpg", vid),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (vid,)).fetchone()
            return _row_to_video(row)
        finally:
            conn.close()


def finish_video(video_id: int, size_bytes: int, duration_sec: float, status: str = "ready") -> Optional[Dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            conn.execute(
                "UPDATE videos SET size_bytes = ?, duration_sec = ?, status = ? WHERE id = ?",
                (size_bytes, round(duration_sec, 1), status, video_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            return _row_to_video(row) if row else None
        finally:
            conn.close()


def fix_stale_videos() -> int:
    """After a crash or power loss a recording row stays 'recording': mark it as incomplete."""
    with _db_lock:
        conn = _connect()
        try:
            cur = conn.execute("UPDATE videos SET status = 'incomplete' WHERE status = 'recording'")
            conn.commit()
            return cur.rowcount
        finally:
            conn.close()


def list_videos(limit: int = 300) -> List[Dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute("SELECT * FROM videos ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            return [_row_to_video(r) for r in rows]
        finally:
            conn.close()


def get_video(video_id: int) -> Optional[Dict[str, Any]]:
    with _db_lock:
        conn = _connect()
        try:
            row = conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone()
            return _row_to_video(row) if row else None
        finally:
            conn.close()


def delete_videos_by_ids(video_ids: List[int]) -> List[Dict[str, Any]]:
    if not video_ids:
        return []
    ph = ",".join("?" for _ in video_ids)
    with _db_lock:
        conn = _connect()
        try:
            rows = conn.execute(f"SELECT * FROM videos WHERE id IN ({ph})", video_ids).fetchall()
            deleted = [_row_to_video(r) for r in rows]
            if deleted:
                conn.execute(f"DELETE FROM videos WHERE id IN ({ph})", video_ids)
                conn.commit()
            return deleted
        finally:
            conn.close()
