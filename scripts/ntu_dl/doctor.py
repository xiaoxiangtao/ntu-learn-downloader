"""Health check: can this machine, and this agent's permissions, run a download right now?

Each check reports ok / missing (blocks downloads) / warn, a detail, and the exact fix, so an agent
can act on ``--json`` output and a person can read the table.
"""
from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
from pathlib import Path

from . import config

OK, MISSING, WARN = "ok", "missing", "warn"
HOSTS = ("https://ntulearn.ntu.edu.sg", "https://ntulearnv1.ntu.edu.sg", "https://ntu-sg.zoom.us")
DEEPEST_RELATIVE_PATH = 220  # longest learn/... path seen in a real course archive


def row(name, status, detail, fix=None) -> dict:
    return {"name": name, "status": status, "detail": detail, "fix": fix}


def check_python() -> dict:
    ok = sys.version_info >= (3, 10)
    return row("Python >= 3.10", OK if ok else MISSING, sys.version.split()[0], None if ok else "Install Python 3.10 or newer.")


def check_packages() -> dict:
    needed = ["requests", "bs4", "playwright", "yt_dlp", "imageio_ffmpeg"] + (["browser_cookie3"] if config.get("auth_mode") == "cookies" else [])
    absent = [m for m in needed if importlib.util.find_spec(m) is None]
    return row("Python packages", MISSING if absent else OK, f"missing: {', '.join(absent)}" if absent else "all present",
               ("python scripts/setup.py --auth cookies" if "browser_cookie3" in absent else "python scripts/setup.py") if absent else None)


def check_browser() -> dict:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            path = Path(p.chromium.executable_path)
            if not path.exists():
                return row("Playwright Chromium", MISSING, "not downloaded", "python scripts/setup.py")
            p.chromium.launch(channel="chromium", headless=True).close()
        return row("Playwright Chromium", OK, "launches headless")
    except Exception as exc:
        return row("Playwright Chromium", MISSING, f"cannot launch: {str(exc)[:160]}",
                   "python scripts/setup.py; if it still fails, the agent sandbox may forbid starting a browser.")


def check_config() -> dict:
    path = config.config_path()
    if not path.exists():
        return row("Config file", MISSING, f"{path} not created yet", "python scripts/setup.py")
    data = config.load()
    return row("Config file", OK if data else WARN, f"{path} (sign-in: {config.get('auth_mode')}"
               + (f", browser: {config.get('browser')})" if config.get("auth_mode") == "cookies" else ")"),
               None if data else "File is empty or unreadable: python scripts/setup.py")


def check_profile_dir() -> dict:
    if config.get("auth_mode") != "profile":
        return row("Sign-in profile folder", OK, "not used (cookie mode)")
    directory = config.profile_dir()
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=directory):
            pass
        return row("Sign-in profile folder", OK, str(directory))
    except OSError as exc:
        fix = ("Fix the folder in NTU_PROFILE_DIR / profile_dir, or remove that setting" if config.get("profile_dir")
               else "Choose a writable workspace: python scripts/setup.py --workspace <PATH>")
        return row("Sign-in profile folder", MISSING, f"{directory}: {exc}", fix)


def check_workspace() -> list[dict]:
    root = config.workspace()
    try:
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=root):
            pass
        rows = [row("Workspace writable", OK, str(root))]
    except OSError as exc:
        return [row("Workspace writable", MISSING, f"{root}: {exc}", "Choose another folder: python scripts/setup.py --workspace <PATH>")]
    if config.WINDOWS:
        longest = len(str(root)) + 1 + DEEPEST_RELATIVE_PATH
        if longest > config.WINDOWS_PATH_LIMIT and not _long_paths_enabled():
            rows.append(row("Windows path length", WARN, f"deep course files could reach ~{longest} characters (limit 260)",
                            "Pick a shorter workspace such as C:\\NTU (python scripts/setup.py --workspace C:\\NTU). Over-long "
                            "names are shortened automatically, so this only affects readability."))
        else:
            rows.append(row("Windows path length", OK, f"~{longest} characters at most"))
    return rows


def _long_paths_enabled() -> bool:
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem") as key:
            return winreg.QueryValueEx(key, "LongPathsEnabled")[0] == 1
    except OSError:
        return False


def check_network() -> list[dict]:
    import requests
    rows = []
    for host in HOSTS:
        try:
            requests.head(host, timeout=10, allow_redirects=False)
            rows.append(row(f"Network {host.split('//')[1]}", OK, "reachable"))
        except requests.RequestException as exc:
            rows.append(row(f"Network {host.split('//')[1]}", MISSING if "ntulearn" in host else WARN, str(exc)[:120],
                            "Check the internet connection, VPN or proxy; an agent sandbox may need network access enabled."))
    return rows


def check_login() -> list[dict]:
    from . import auth
    mode = config.get("auth_mode")
    label = "built-in browser profile" if mode == "profile" else f"{config.get('browser')} cookies"
    try:
        with auth.browser_context() as context:
            user = auth.require_login(context)
            zoom = auth.zoom_signed_in(context)
    except auth.AuthError as exc:
        fix = "python scripts/ntu.py login" if mode == "profile" else str(exc)
        return [row(f"NTULearn login ({label})", MISSING, str(exc)[:200], fix)]
    except Exception as exc:  # browser crash, sandbox refusal, timeout: still a readable diagnosis
        return [row(f"NTULearn login ({label})", MISSING, f"{type(exc).__name__}: {config.redact(exc)[:160]}",
                    "Rerun doctor; if it persists, the agent sandbox may forbid starting the browser or reaching NTULearn.")]
    return [row(f"NTULearn login ({label})", OK, f"signed in as {user.get('userName')}"),
            row("Zoom login (only for Zoom recordings)", OK if zoom else WARN, "signed in" if zoom else "not signed in",
                None if zoom else "python scripts/ntu.py login --zoom")]


def check_courses() -> dict:
    n = len(config.courses())
    return row("Courses selected", OK if n else MISSING, f"{n} course(s)", None if n else "python scripts/ntu.py courses, then --add <CODE>")


def run(skip_login: bool = False) -> list[dict]:
    rows = [check_python(), check_config(), check_packages()]
    if rows[-1]["status"] == MISSING:
        return rows
    rows += [*check_workspace(), check_profile_dir(), *check_network(), check_browser()]
    if not skip_login and all(r["status"] != MISSING for r in rows):
        rows += check_login()
    return rows + [check_courses()]


def render(rows: list[dict]) -> str:
    mark = {OK: "[ok]", MISSING: "[--]", WARN: "[!!]"}
    width = max(len(r["name"]) for r in rows) + 2
    lines = ["", "Environment"] + [f"  {mark[r['status']]} {r['name']:<{width}} {r['detail']}" for r in rows]
    if fixes := [r for r in rows if r["fix"]]:
        lines += ["", "Next steps"] + [f"  - {r['name']}: {r['fix']}" for r in fixes]
    blocking = sum(r["status"] == MISSING for r in rows)
    lines += ["", "Ready: run `python scripts/ntu.py update`." if not blocking else f"{blocking} blocking problem(s) above.", ""]
    return os.linesep.join(lines)
