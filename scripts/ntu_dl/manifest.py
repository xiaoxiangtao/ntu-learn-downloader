"""``course_manifest.json``: the incremental record of everything downloaded for one course.

Every write merges by a stable key instead of replacing whole arrays, so entries the user marked
(``status`` starting with ``deleted``), extra fields, and items that disappeared from the course page
all survive a re-run. A timestamped backup is taken before the first write of each run.
"""
from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

KEEP_BACKUPS = 10


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    folder = path.parent / ".manifest-backups"
    folder.mkdir(exist_ok=True)
    target = folder / f"course_manifest.{time.strftime('%Y%m%d-%H%M%S')}.json"
    shutil.copy2(path, target)
    for old in sorted(folder.glob("course_manifest.*.json"))[:-KEEP_BACKUPS]:
        old.unlink()
    return target


def save(path: Path, data: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def is_deleted(entry: dict | None) -> bool:
    return bool(entry) and str(entry.get("status", "")).startswith("deleted")


def index(entries: list[dict], key) -> dict:
    return {key(e): e for e in entries if key(e)}


def merge(old: list[dict], new: list[dict], key) -> list[dict]:
    """Update old entries with new results, keep old ones no longer listed online, preserve deletions."""
    merged = index(old, key)
    for entry in new:
        k = key(entry)
        previous = merged.get(k)
        if is_deleted(previous):
            continue
        merged[k] = {**(previous or {}), **entry, "online": True}
    listed = {key(e) for e in new}
    for k, entry in merged.items():
        if k not in listed and entry.get("online", True) and not is_deleted(entry):
            entry["online"] = False
    return list(merged.values())


def local_file(entry: dict | None, workspace: Path) -> Path | None:
    """The entry's file if it still exists on disk (local_path is stored relative to the workspace)."""
    if not entry or not entry.get("local_path"):
        return None
    path = Path(entry["local_path"])
    path = path if path.is_absolute() else workspace / path
    return path if path.exists() and path.stat().st_size > 0 else None
