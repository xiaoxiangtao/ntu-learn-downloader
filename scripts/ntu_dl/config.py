"""Every machine-specific setting, resolved as: NTU_* environment variable > config file > default.

The config file lives outside the repo (``%APPDATA%\\ntu-learn-downloader\\config.json`` on
Windows, ``~/.config/ntu-learn-downloader/config.json`` elsewhere) and is written by
``scripts/setup.py`` and ``scripts/ntu.py courses``. No absolute path is hardcoded anywhere else.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
from pathlib import Path

SKILL_ROOT = Path(__file__).resolve().parents[2]
WINDOWS = sys.platform == "win32"
ENV = {"workspace": "NTU_WORKSPACE", "auth_mode": "NTU_AUTH_MODE", "browser": "NTU_BROWSER", "profile_dir": "NTU_PROFILE_DIR"}
DEFAULTS = {"auth_mode": "profile", "browser": "chrome"}
AUTH_MODES = ("profile", "cookies")
BROWSERS = ("chrome", "edge", "firefox", "brave", "chromium")
# Windows refuses paths of 260+ characters unless long paths are enabled machine-wide.
WINDOWS_PATH_LIMIT = 259


class AuthError(RuntimeError):
    """Login or access problem, with a message that says what the user must do."""


def config_path() -> Path:
    if env := os.environ.get("NTU_CONFIG") or os.environ.get("NTU_SKILL_CONFIG"):
        return Path(env).expanduser()
    base = os.environ.get("APPDATA") if WINDOWS else os.environ.get("XDG_CONFIG_HOME")
    return Path(base or Path.home() / ".config").expanduser() / "ntu-learn-downloader" / "config.json"


def load() -> dict:
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except (OSError, ValueError) as exc:  # ValueError covers bad JSON and bad UTF-8
        print(f"[config] ignoring unreadable {path}: {exc}", file=sys.stderr)
        return {}
    return data if isinstance(data, dict) else {}


def save(**updates) -> Path:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {**load(), **{k: (str(v) if isinstance(v, Path) else v) for k, v in updates.items() if v is not None}}
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return path


def get(key: str):
    if (env := ENV.get(key)) and os.environ.get(env):
        return os.environ[env]
    value = load().get(key)
    return value if value not in (None, "") else DEFAULTS.get(key)


def workspace() -> Path:
    # v0.1 called it workspace_root (and NTU_WORKSPACE_ROOT); keep honouring it so old archives are found.
    legacy = os.environ.get("NTU_WORKSPACE_ROOT") or load().get("workspace_root")
    return Path(get("workspace") or legacy or Path.cwd()).expanduser().resolve()


def courses_dir() -> Path:
    # v0.1 allowed a custom courses_dir; honour it so an existing archive keeps being updated in place.
    legacy = os.environ.get("NTU_COURSES_DIR") or load().get("courses_dir")
    return Path(legacy).expanduser() if legacy else workspace() / "learn"


def log_dir() -> Path:
    return workspace() / "log"


def profile_dir() -> Path:
    return Path(get("profile_dir") or workspace() / ".auth" / "browser-profile").expanduser()


def courses() -> list[dict]:
    return load().get("courses", [])


def stored_path(path: Path) -> str:
    """How a file is recorded in a manifest: relative to the workspace when inside it, absolute otherwise
    (a v0.1 courses_dir may live elsewhere)."""
    try:
        return str(path.resolve().relative_to(workspace()))
    except ValueError:
        return str(path.resolve())


def venv_python(venv: Path) -> Path:
    return venv / ("Scripts/python.exe" if WINDOWS else "bin/python")


def folder_name(label: str) -> str:
    """A course label as a folder name that is legal on Windows, macOS and Linux."""
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", label).strip(" .") or "course"


def safe_name(value: str, fallback: str = "unnamed") -> str:
    # Unchanged since v0.1: a different rule would rename, and so re-download, every existing file.
    name = re.sub(r"[^A-Za-z0-9._() -]+", "_", value or fallback).strip(" ._")
    return fallback if name.lower() in {"", "ultradocumentbody"} else name


WINDOWS_RESERVED = {"con", "prn", "aux", "nul", *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}
TEMP_SUFFIX_ROOM = 16  # headroom so short temporary siblings (.ntu-XXXX.tmp, .ntu-XXXX/) also fit


def fit_path(target: Path) -> Path:
    """On Windows, rename device names (CON, NUL...) and shorten a file name so that the file and its
    temporary siblings stay under the 260-character path limit. Deterministic, so reruns find it."""
    if not WINDOWS:
        return target
    if target.stem.split(".")[0].lower() in WINDOWS_RESERVED:
        target = target.with_name("_" + target.name)
    overflow = len(str(target.resolve())) + TEMP_SUFFIX_ROOM - WINDOWS_PATH_LIMIT
    if overflow <= 0:
        return target
    keep = len(target.stem) - overflow - 9
    if keep < 8:
        raise OSError(f"Folder path too long for Windows ({len(str(target.parent.resolve()))} characters): "
                      f"choose a shorter workspace, e.g. `python scripts/setup.py --workspace C:\\NTU`.")
    digest = hashlib.sha1(target.name.encode()).hexdigest()[:8]
    short = target.with_name(f"{target.stem[:keep]}~{digest}{target.suffix}")
    logging.getLogger("paths").warning("Path too long for Windows, saving as %s", short.name)
    return short


def redact(text: str) -> str:
    """Drop signed tokens (query strings, Kaltura ``/ks/<token>`` path parts) from any URL in a message."""
    text = re.sub(r"/ks/[^/\s\"']+", "/ks/<redacted>", str(text))
    return re.sub(r"(https?://[^\s?\"']+)\?[^\s\"']*", r"\1?<redacted>", text)


def setup_logging(name: str) -> Path:
    directory = log_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{name}.log"
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s", force=True,
                        handlers=[logging.FileHandler(path, encoding="utf-8"), logging.StreamHandler()])
    return path
