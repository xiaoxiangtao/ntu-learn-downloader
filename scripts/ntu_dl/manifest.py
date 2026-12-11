"""``course_manifest.json``: the incremental record of everything downloaded for one course.

Every write merges by a stable key instead of replacing whole arrays, so entries the user marked
(``status`` starting with ``deleted``), extra fields, and items that disappeared from the course page
all survive a re-run. A timestamped backup is taken before the first write of each run.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from pathlib import Path

from . import config

KEEP_BACKUPS = 10


def load(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def backup(path: Path, data: dict) -> Path | None:
    """Back up the manifest as loaded (already cleaned of credentials by the caller)."""
    if not path.exists():
        return None
    folder = path.parent / ".manifest-backups"
    folder.mkdir(exist_ok=True)
    target = folder / f"course_manifest.{time.strftime('%Y%m%d-%H%M%S')}.json"
    target.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for old in sorted(folder.glob("course_manifest.*.json"))[:-KEEP_BACKUPS]:
        old.unlink()
    return target


def save(path: Path, data: dict) -> None:
    replace_atomically(path, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def temp_beside(path: Path) -> Path:
    """An exclusively created, hidden temporary file in the target's folder (same file system, never an existing file)."""
    fd, name = tempfile.mkstemp(prefix=".ntu-", suffix=".tmp", dir=path.parent)
    os.close(fd)
    return Path(name)


def replace_atomically(path: Path, content: bytes) -> None:
    tmp = temp_beside(path)
    try:
        tmp.write_bytes(content)
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def is_deleted(entry: dict | None) -> bool:
    return bool(entry) and str(entry.get("status", "")).startswith("deleted")


def index(entries: list[dict], key) -> dict:
    return {key(e): e for e in entries if key(e)}


def merge(old: list[dict], new: list[dict], key) -> list[dict]:
    """Update old entries with new results, keep old ones no longer listed online, preserve deletions.
    Old entries without a usable key cannot be matched and are kept exactly as they are."""
    keyless = [e for e in old if not key(e)]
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
    return list(merged.values()) + keyless


def _abs(local_path: str, workspace: Path) -> Path:
    path = Path(local_path)
    return path if path.is_absolute() else workspace / path


def owners(entries: list[dict], ident, workspace: Path) -> dict[str, set]:
    """Which resource ids each recorded file path belongs to (case-insensitive, as on Windows/macOS)."""
    found: dict[str, set] = {}
    for e in entries:
        if e.get("local_path") and ident(e):
            found.setdefault(str(_abs(e["local_path"], workspace).resolve()).lower(), set()).add(ident(e))
    return found


def local_file(entry: dict | None, workspace: Path, owned: dict[str, set], ident: str) -> Path | None:
    """The entry's file, if it is a non-empty regular file that belongs to this resource alone.
    A path two resources were (wrongly) given by an older version is trusted for neither."""
    if not entry or not entry.get("local_path"):
        return None
    path = _abs(entry["local_path"], workspace)
    if owned.get(str(path.resolve()).lower(), {ident}) != {ident}:
        return None
    return path if path.is_file() and path.stat().st_size > 0 else None


def claim(path: Path, ident: str, tag: str, owned: dict[str, set]) -> Path:
    """A path for this resource: the natural one if free or already ours, else with `` (tag)`` appended.
    Checked after Windows shortening, so two long names can never collapse onto one file."""
    candidates = [path, path.with_name(f"{path.stem} ({tag}){path.suffix}")]
    candidates += [path.with_name(f"{path.stem} ({tag}-{n}){path.suffix}") for n in range(2, 100)]
    for raw in candidates:
        candidate = config.fit_path(raw)
        if owned.get(str(candidate.resolve()).lower(), {ident}) == {ident}:
            owned[str(candidate.resolve()).lower()] = {ident}
            return candidate
    raise OSError(f"no free file name for {path.name}")


def existing(path: Path) -> Path | None:
    return path if path.is_file() and path.stat().st_size > 0 else None
