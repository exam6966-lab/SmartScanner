"""One-time migration of legacy image names (IMG_N.jpg) to '<quality>-IMG-<N>.jpg'.

Safe by design:
  * idempotent - already migrated records are skipped;
  * the SQLite database is copied before anything changes;
  * every rename is written to a manifest so it can be reverted with --rollback.

Usage:
  python migrate_names.py              # migrate (also runs automatically on service start)
  python migrate_names.py --rollback   # revert the most recent migration
"""

import json
import logging
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import config
import db

log = logging.getLogger("smartscanner.migrate")

BACKUP_ROOT = config.DATA_DIR / "backup-rename"


def _needs_migration(item: Dict[str, Any]) -> bool:
    return item["filename"] != db.image_names(item["resolution_label"], item["id"])["filename"]


def run() -> Dict[str, Any]:
    """Rename legacy files and records. Returns a summary dict."""
    config.ensure_dirs()
    pending = [i for i in db.list_images(limit=100000) if _needs_migration(i)]
    if not pending:
        return {"migrated": 0, "skipped": 0, "backup": None}

    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = BACKUP_ROOT / stamp
    backup_dir.mkdir(parents=True, exist_ok=True)
    if config.DB_PATH.is_file():
        shutil.copy2(config.DB_PATH, backup_dir / "smartscanner.db")

    manifest: List[Dict[str, Any]] = []
    migrated = 0
    skipped = 0
    for item in pending:
        names = db.image_names(item["resolution_label"], item["id"])
        old_scan = config.SCANS_DIR / item["filename"]
        old_thumb = config.THUMBS_DIR / item["thumb_filename"]
        new_scan = config.SCANS_DIR / names["filename"]
        new_thumb = config.THUMBS_DIR / names["thumb_filename"]
        if new_scan.exists() or new_thumb.exists():
            skipped += 1
            log.warning("Skipping image %s: target name already exists.", item["id"])
            continue
        entry = {
            "id": item["id"],
            "old": {
                "display_name": item["display_name"],
                "filename": item["filename"],
                "thumb_filename": item["thumb_filename"],
            },
            "new": names,
            "scan_moved": False,
            "thumb_moved": False,
        }
        try:
            if old_scan.exists():
                old_scan.rename(new_scan)
                entry["scan_moved"] = True
            if old_thumb.exists():
                old_thumb.rename(new_thumb)
                entry["thumb_moved"] = True
            db.update_image_files(
                item["id"], names["display_name"], names["filename"], names["thumb_filename"]
            )
            migrated += 1
            manifest.append(entry)
        except OSError as exc:
            skipped += 1
            log.error("Could not migrate image %s: %s", item["id"], exc)
            # Undo a half-finished rename for this record
            if entry["scan_moved"] and new_scan.exists() and not old_scan.exists():
                new_scan.rename(old_scan)
            if entry["thumb_moved"] and new_thumb.exists() and not old_thumb.exists():
                new_thumb.rename(old_thumb)

    (backup_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    log.info("Image name migration finished: %s migrated, %s skipped.", migrated, skipped)
    return {"migrated": migrated, "skipped": skipped, "backup": str(backup_dir)}


def rollback() -> Dict[str, Any]:
    """Revert the most recent migration using its manifest."""
    if not BACKUP_ROOT.is_dir():
        return {"reverted": 0, "message": "No migration backup found."}
    runs = sorted(p for p in BACKUP_ROOT.iterdir() if (p / "manifest.json").is_file())
    if not runs:
        return {"reverted": 0, "message": "No migration manifest found."}
    latest = runs[-1]
    manifest = json.loads((latest / "manifest.json").read_text(encoding="utf-8"))
    reverted = 0
    for entry in manifest:
        new, old = entry["new"], entry["old"]
        src_scan = config.SCANS_DIR / new["filename"]
        src_thumb = config.THUMBS_DIR / new["thumb_filename"]
        if src_scan.exists():
            src_scan.rename(config.SCANS_DIR / old["filename"])
        if src_thumb.exists():
            src_thumb.rename(config.THUMBS_DIR / old["thumb_filename"])
        db.update_image_files(
            entry["id"], old["display_name"], old["filename"], old["thumb_filename"]
        )
        reverted += 1
    (latest / "manifest.json").rename(latest / "manifest.reverted.json")
    return {"reverted": reverted, "message": f"Reverted {reverted} image(s) from {latest.name}."}


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = argv if argv is not None else sys.argv[1:]
    db.init_db()
    if "--rollback" in args:
        print(rollback()["message"])
        return 0
    res = run()
    print(f"Migrated: {res['migrated']}  Skipped: {res['skipped']}  Backup: {res['backup']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
