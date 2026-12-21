"""Safe remote update checker and applier (GitHub releases/tags with rollback)."""

import json
import subprocess
import urllib.request
from pathlib import Path
from typing import Any, Dict

import config
import db


def _ver_tuple(v: str):
    parts = []
    for piece in (v or "").lstrip("v").split("."):
        num = "".join(ch for ch in piece if ch.isdigit())
        parts.append(int(num) if num else 0)
    return tuple(parts)


def _get_repo() -> str:
    s = db.get_settings()
    return (s.get("github_repo") or config.GITHUB_REPO or "").strip()


def check_for_update() -> Dict[str, Any]:
    repo = _get_repo()
    current = config.APP_VERSION
    if not repo or "/" not in repo:
        return {
            "configured": False,
            "current_version": current,
            "latest_version": None,
            "update_available": False,
            "message": "GitHub repository is not configured yet (format: owner/repo).",
        }

    url = f"https://api.github.com/repos/{repo}/releases/latest"
    req = urllib.request.Request(url, headers={"User-Agent": f"SmartScanner/{current}"})
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        latest = (data.get("tag_name") or "").lstrip("v").strip()
        notes = (data.get("body") or "").strip()[:600]
        html_url = data.get("html_url")
        available = bool(latest and _ver_tuple(latest) > _ver_tuple(current))
        return {
            "configured": True,
            "repo": repo,
            "current_version": current,
            "latest_version": latest or current,
            "update_available": available,
            "release_notes": notes,
            "release_url": html_url,
            "message": "Update available." if available else "Already on the latest version.",
        }
    except Exception as exc:
        return {
            "configured": True,
            "repo": repo,
            "current_version": current,
            "latest_version": None,
            "update_available": False,
            "message": f"Could not check GitHub updates: {exc}",
        }


def apply_update(ref: str = "") -> Dict[str, Any]:
    script = config.BASE_DIR / "update.sh"
    if not script.is_file():
        raise RuntimeError("update.sh script not found.")
    cmd = ["sudo", "-n", str(script), "-y"]
    if ref:
        cmd += ["--ref", ref]
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        out, _ = proc.communicate(timeout=180)
    except subprocess.TimeoutExpired:
        proc.kill()
        raise RuntimeError("Update timed out.")
    if proc.returncode != 0:
        raise RuntimeError(f"Update failed and rolled back if applicable:\n{out[-1200:]}")
    return {
        "ok": True,
        "output": out[-1200:],
        "message": "Update started. Progress is written to /var/log/smartscanner-update.log.",
    }
