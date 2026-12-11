"""How the downloader gets an NTULearn (and Zoom) session.

``profile`` (default): a browser profile owned by this tool. The user signs in once in a visible
window (``ntu.py login``); every later run reuses that session headlessly. It never touches the
user's everyday browser, so it needs no Full Disk Access on macOS, no admin rights on Windows, and
is unaffected by Chrome's app-bound cookie encryption.

``cookies``: copy cookies from the user's everyday browser with ``browser_cookie3``. Convenient
where it works, but macOS requires Full Disk Access for the process reading them, and on Windows
Chrome/Edge cookies are locked while the browser runs and app-bound encrypted since Chrome 127.
Cookie values are only ever held in memory; they are never printed, logged or saved.
"""
from __future__ import annotations

import sys
import time
from contextlib import contextmanager
from urllib.parse import urlparse
from typing import Iterator

import requests

from . import config
from .config import AuthError  # noqa: F401  (re-exported)

NTU = "https://ntulearn.ntu.edu.sg"
ME = f"{NTU}/learn/api/public/v1/users/me"
ZOOM_PROFILE = "https://ntu-sg.zoom.us/profile"
COOKIE_DOMAINS = ("ntulearn.ntu.edu.sg", "ntulearnv1.ntu.edu.sg", "ntu.edu.sg", "zoom.us")
# Headless Chromium announces itself as "HeadlessChrome", which some video players refuse.
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64)" if config.WINDOWS else "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)") \
    + " AppleWebKit/537.36 (KHTML, like Gecko) Chrome/142.0.0.0 Safari/537.36"
LOGIN_TIMEOUT_S = 600


def _permission_hint(browser: str) -> str:
    if sys.platform == "darwin":
        return (f"macOS blocked this process from reading {browser}'s data. The app that runs this command "
                "(Terminal, your IDE or the agent app) would need Full Disk Access in System Settings > Privacy & "
                "Security. Simpler: switch to the built-in browser profile with `python scripts/setup.py --auth profile`.")
    return f"Could not read {browser}'s cookie files: {{err}}. Switch to `python scripts/setup.py --auth profile`."


def _cookie_failure_hint(browser: str, err: Exception) -> str:
    text = str(err)
    if config.WINDOWS and "lock" in text.lower():
        return f"{browser} keeps its cookie database locked while it runs. Close {browser} completely and retry, or use `--auth profile`."
    if config.WINDOWS and browser in {"chrome", "edge", "brave", "chromium"}:
        return (f"Could not decrypt {browser} cookies ({text[:120]}). Chrome 127+ and Edge encrypt cookies with an "
                "app-bound key that other programs cannot read without admin rights. Use `--auth profile` (recommended) "
                "or `--browser firefox`.")
    return f"Could not load {browser} cookies: {text[:200]}"


def browser_cookies() -> list[dict]:
    browser = config.get("browser")
    try:
        import browser_cookie3
    except ImportError as exc:
        raise AuthError("Cookie mode needs browser_cookie3: run `python scripts/setup.py --auth cookies` to install it.") from exc
    loader = getattr(browser_cookie3, browser, None)
    if loader is None:
        raise AuthError(f"Unsupported browser {browser!r}; choose one of {', '.join(config.BROWSERS)}.")
    cookies = []
    for domain in COOKIE_DOMAINS:
        try:
            jar = loader(domain_name=domain)
        except PermissionError as exc:
            raise AuthError(_permission_hint(browser).format(err=exc)) from exc
        except Exception as exc:  # browser_cookie3 raises many unrelated types for the same problem
            raise AuthError(_cookie_failure_hint(browser, exc)) from exc
        for c in jar:
            item = {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path or "/", "secure": bool(c.secure)}
            if c.expires:
                item["expires"] = float(c.expires)
            cookies.append(item)
    return cookies


@contextmanager
def browser_context(headless: bool = True) -> Iterator:
    """One Playwright context for a whole run; profile mode keeps its cookies on disk between runs."""
    from playwright.sync_api import Error as PlaywrightError, sync_playwright

    with sync_playwright() as p:
        try:
            if config.get("auth_mode") == "cookies":
                browser = p.chromium.launch(channel="chromium", headless=headless)
                context = browser.new_context(user_agent=UA, accept_downloads=True)
                context.add_cookies(browser_cookies())
            else:
                directory = config.profile_dir()
                directory.mkdir(parents=True, exist_ok=True)
                context = p.chromium.launch_persistent_context(str(directory), channel="chromium", headless=headless,
                                                               user_agent=UA, accept_downloads=True)
        except PlaywrightError as exc:
            message = str(exc)
            if "Executable doesn't exist" in message:
                raise AuthError("Playwright's Chromium is not installed: run `python scripts/setup.py`.") from exc
            if "ProcessSingleton" in message or "already in use" in message or "SingletonLock" in message:
                raise AuthError("The download browser profile is already open (a login window or another run). Close it and retry.") from exc
            raise
        try:
            yield context
        finally:
            context.close()


def whoami(context) -> dict | None:
    """The signed-in user, or None for 401s, sign-in pages served as 200 HTML, and network errors."""
    try:
        response = context.request.get(ME, timeout=30000)
        user = response.json() if response.ok else None
    except Exception:  # Playwright timeout/network error, or a non-JSON body
        return None
    return user if isinstance(user, dict) and user.get("id") else None


def zoom_signed_in(context) -> bool:
    try:
        response = context.request.get(ZOOM_PROFILE, timeout=30000)
    except Exception:
        return False
    host = urlparse(response.url).hostname or ""
    return response.ok and (host == "zoom.us" or host.endswith(".zoom.us")) and "signin" not in response.url and "login" not in response.url


def _silent_sso(context) -> dict | None:
    """Blackboard's own session cookie dies with the browser, but the Microsoft SSO cookie behind it
    lasts months, so opening NTULearn signs back in without MFA."""
    try:
        page = context.new_page()
        try:
            page.goto(NTU, wait_until="domcontentloaded", timeout=60000)
            for _ in range(20):
                page.wait_for_timeout(1500)
                if user := whoami(context):
                    return user
        finally:
            page.close()
    except Exception:  # timeout or network error: fall through to the "please sign in" message
        return None
    return None


def require_login(context) -> dict:
    if user := whoami(context) or (config.get("auth_mode") != "cookies" and _silent_sso(context)):
        return user
    if config.get("auth_mode") == "cookies":
        raise AuthError(f"NTULearn rejected the {config.get('browser')} session (HTTP 401). Sign in to NTULearn in that browser and retry.")
    raise AuthError("Not signed in to NTULearn, or the session expired. Run `python scripts/ntu.py login` and sign in in the window that opens.")


def requests_session(context) -> requests.Session:
    """A requests session carrying the context's NTULearn cookies, for plain file downloads."""
    session = requests.Session()
    session.headers["User-Agent"] = UA
    for c in context.cookies():
        if c["domain"].lstrip(".") == "ntu.edu.sg" or c["domain"].endswith(".ntu.edu.sg"):
            session.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"], secure=c.get("secure", False))
    return session


def _wait_until(check, label: str) -> bool:
    deadline = time.monotonic() + LOGIN_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            if check():
                return True
        except Exception:  # page navigations during SSO can interrupt a probe; just poll again
            pass
        time.sleep(3)
    print(f"Timed out after {LOGIN_TIMEOUT_S // 60} minutes waiting for {label} sign-in.")
    return False


def login(zoom: bool = False) -> dict:
    """Open a visible window on the tool's own profile and wait until the user has signed in."""
    if config.get("auth_mode") == "cookies":
        with browser_context() as context:
            user = require_login(context)
            if zoom and not zoom_signed_in(context):
                raise AuthError(f"Not signed in to Zoom in {config.get('browser')}. Sign in at https://ntu-sg.zoom.us with NTU SSO and retry.")
            return user
    with browser_context(headless=False) as context:
        try:
            return _interactive_login(context, zoom)
        except AuthError:
            raise
        except Exception as exc:  # e.g. NTULearn unreachable or the window was closed
            raise AuthError(f"Sign-in could not be completed: {type(exc).__name__}: {config.redact(exc)[:160]}") from exc


def _interactive_login(context, zoom: bool) -> dict:
    page = context.pages[0] if context.pages else context.new_page()
    if not whoami(context):
        page.goto(NTU, wait_until="domcontentloaded")
        print("A browser window has opened. Sign in to NTULearn there (NTU SSO / MFA); this waits up to 10 minutes.")
        if not _wait_until(lambda: whoami(context), "NTULearn"):
            raise AuthError("NTULearn sign-in was not completed.")
    user = whoami(context)
    print(f"NTULearn: signed in as {user.get('userName')}.")
    if zoom and not zoom_signed_in(context):
        zoom_page = context.new_page()
        zoom_page.goto("https://ntu-sg.zoom.us/signin", wait_until="domcontentloaded")
        print("Now sign in to Zoom in the new tab (choose SSO, domain ntu-sg).")
        if not _wait_until(lambda: zoom_signed_in(context), "Zoom"):
            raise AuthError("Zoom sign-in was not completed.")
        print("Zoom: signed in.")
    return user
