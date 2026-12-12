"""Zoom cloud recordings linked from a course (external links to ``*.zoom.us/rec/share|play``).

NTU recordings need a signed-in Zoom user plus the passcode the lecturer puts in the link's
description. The share page is opened in the run's browser context (signed in via
``ntu.py login --zoom``), the signed MP4 URL the player requests is captured, and the file is
streamed with the same cookies. Passcodes are used in memory only and never written to the manifest.
"""
from __future__ import annotations

import hashlib
import logging
import re
from pathlib import Path
from urllib.parse import urlparse

import requests

from . import auth, blackboard, config, manifest

LOG = logging.getLogger("zoom")
ZOOM_PATH = re.compile(r"^/rec/(share|play)/")
# Zoom's own label first; "Password"/"密码" only when there is none. The value stops at CJK punctuation.
PASS_RES = [re.compile(r"(?:Access\s+)?Pass\s*code\s*[:：]\s*([^\s，。；、]+)", re.I),
            re.compile(r"(?:Password|密码)\s*[:：]\s*([^\s，。；、]+)", re.I)]


def passcode_in(text: str) -> str | None:
    """The passcode written in a description, or None when absent or ambiguous (then --zoom-passcode)."""
    for pattern in PASS_RES:
        values = {v for v in pattern.findall(text) if not v.endswith((":", "："))}
        if values:
            return values.pop() if len(values) == 1 else None
    return None


def on_zoom(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (host == "zoom.us" or host.endswith(".zoom.us"))


def is_zoom(url: str) -> bool:
    try:
        return on_zoom(url) and bool(ZOOM_PATH.match(urlparse(url).path))
    except ValueError:  # malformed link in a course item
        return False


def links(items: list[dict]) -> list[dict]:
    found = []
    for item in items:
        raw = (blackboard.detail(item) or {}).get("url") or ""
        url = raw.split("?")[0].split("#")[0]  # a ?pwd= query would be a credential: never stored or used as a key
        if item.get("contentHandler") == "resource/x-bb-externallink" and is_zoom(raw):
            passcode = passcode_in(blackboard.text_of(item))
            found.append({"content_id": item["id"], "title": " - ".join(item["_path"] + [item.get("title", "")]),
                          "share_url": url, "_open_url": raw, "_passcode": passcode})
    return found


def _is_media(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.scheme == "https" and (parsed.hostname or "").endswith(".zoom.us") and parsed.path.endswith(".mp4") \
        and (parsed.hostname or "").startswith("ssrweb")


def _capture_mp4(context, open_url: str, share_url: str, passcode: str | None) -> str:
    page, urls = context.new_page(), []
    page.on("request", lambda r: urls.append(r.url) if _is_media(r.url) else None)
    try:
        page.goto(open_url, wait_until="networkidle", timeout=90000)
        if "signin" in page.url:
            raise auth.AuthError("Zoom asked to sign in: run `python scripts/ntu.py login --zoom`.")
        if not on_zoom(page.url):  # the page actually shown, scheme and host included
            raise RuntimeError("the share link did not stay on an HTTPS Zoom page; not entering the passcode")
        box = page.locator("input[type=password]:visible")
        if box.count():
            if not passcode:
                raise RuntimeError("the recording needs a passcode that was not recognised in the course item; "
                                   "pass it with --zoom-passcode CONTENT_ID=CODE")
            try:
                box.first.fill(passcode)
                page.keyboard.press("Enter")
            except Exception:  # Playwright's error text can quote the filled value
                raise RuntimeError("could not enter the passcode on the Zoom page") from None
        for _ in range(40):
            if urls:
                break
            page.wait_for_timeout(1000)
        if not urls:
            raise RuntimeError("no video request captured (wrong passcode, or the page layout changed)")
        if page.get_by_text(re.compile(r"^Recording \d+")).count() > 1:
            LOG.warning("Share page lists several recordings; only the first is downloaded url=%s", share_url)
        return urls[0]
    finally:
        try:
            page.close()
        except Exception:
            pass


def _download(context, mp4_url: str, target: Path) -> int:
    session = requests.Session()
    for c in context.cookies():
        if c["domain"].lstrip(".") == "zoom.us" or c["domain"].endswith(".zoom.us"):
            session.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"], secure=c.get("secure", False))
    part = manifest.temp_beside(target)
    with session.get(mp4_url, headers={"User-Agent": auth.UA, "Referer": "https://ntu-sg.zoom.us/"}, stream=True, timeout=60) as r:
        r.raise_for_status()
        if r.headers.get("Content-Type", "").lower().startswith(("text/", "application/json")):
            raise RuntimeError(f"Zoom returned {r.headers.get('Content-Type')} instead of a video")
        total, done = int(r.headers.get("Content-Length", 0)), 0
        with open(part, "wb") as handle:
            for chunk in r.iter_content(8 << 20):
                handle.write(chunk)
                done += len(chunk)
    if not done or (total and done != total):
        part.unlink()
        raise RuntimeError(f"incomplete download {done}/{total or '?'} bytes")
    part.replace(target)
    return done


def _clean(entries: list[dict]) -> list[dict]:
    """Older manifests stored the passcode and possibly a share URL with ?pwd=: never keep either."""
    return [{**{k: v for k, v in e.items() if k != "passcode"}, "share_url": (e.get("share_url") or "").split("?")[0] or None}
            for e in entries]


def sync(context, items: list[dict], course_dir: Path, data: dict, passcodes: dict | None = None) -> dict:
    ident = lambda e: e.get("share_url")  # noqa: E731
    old_entries = _clean(data.get("zoom_recordings", []))
    found, counts = links(items), {"new": 0, "cached": 0, "failed": 0}
    if not found:
        if old_entries:  # every Zoom link was removed from the course
            data["zoom_recordings"] = manifest.merge(old_entries, [], ident)
        return counts
    workspace, results = config.workspace(), []
    previous = manifest.index(old_entries, ident)
    owned = manifest.owners(old_entries, ident, workspace)
    for link in found:
        passcode, open_url = (passcodes or {}).get(link["content_id"]) or link.pop("_passcode"), link.pop("_open_url")
        link.pop("_passcode", None)
        link["has_passcode"] = bool(passcode)
        old = previous.get(link["share_url"])
        if manifest.is_deleted(old):
            continue
        path = manifest.local_file(old, workspace, owned, link["share_url"])
        if not path:
            tag = hashlib.sha1(link["share_url"].encode()).hexdigest()[:8]
            target = manifest.claim(course_dir / "zoom_recordings" / f"{config.safe_name(link['title'], 'zoom_recording')}.mp4",
                                    link["share_url"], tag, owned)
            path = manifest.existing(target)
        if path:
            results.append({**link, "status": "cached", "local_path": config.stored_path(path)})
            counts["cached"] += 1
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            size = _download(context, _capture_mp4(context, open_url, link["share_url"], passcode), target)
        except auth.AuthError:
            raise
        except Exception as exc:  # includes Playwright timeouts: one bad recording must not stop the run
            error = config.redact(exc)[:300]
            LOG.error("Zoom recording failed title=%s error=%s", link["title"], error)
            results.append({**link, "status": "failed", "error": error})
            counts["failed"] += 1
            continue
        LOG.info("Downloaded Zoom recording %s bytes=%d", target.name, size)
        results.append({**link, "status": "downloaded", "local_path": config.stored_path(target), "bytes": size})
        counts["new"] += 1
    data["zoom_recordings"] = manifest.merge(old_entries, results, ident)
    return counts
