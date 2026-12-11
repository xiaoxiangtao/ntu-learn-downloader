"""Zoom cloud recordings linked from a course (external links to ``*.zoom.us/rec/share|play``).

NTU recordings need a signed-in Zoom user plus the passcode the lecturer puts in the link's
description. The share page is opened in the run's browser context (signed in via
``ntu.py login --zoom``), the signed MP4 URL the player requests is captured, and the file is
streamed with the same cookies. Passcodes are used in memory only and never written to the manifest.
"""
from __future__ import annotations

import logging
import re
from pathlib import Path
from urllib.parse import urlparse

import requests

from . import auth, blackboard, config, manifest

LOG = logging.getLogger("zoom")
ZOOM_PATH = re.compile(r"^/rec/(share|play)/")
PASS_RE = re.compile(r"Passcode\s*[:：]\s*(\S+)", re.I)


def is_zoom(url: str) -> bool:
    parsed = urlparse(url)
    host = parsed.hostname or ""
    return parsed.scheme == "https" and (host == "zoom.us" or host.endswith(".zoom.us")) and bool(ZOOM_PATH.match(parsed.path))


def links(items: list[dict]) -> list[dict]:
    found = []
    for item in items:
        raw = (blackboard.detail(item) or {}).get("url") or ""
        url = raw.split("?")[0].split("#")[0]  # a ?pwd= query would be a credential: never stored or used as a key
        if item.get("contentHandler") == "resource/x-bb-externallink" and is_zoom(raw):
            match = PASS_RE.search(blackboard.text_of(item))
            found.append({"content_id": item["id"], "title": " - ".join(item["_path"] + [item.get("title", "")]),
                          "share_url": url, "_open_url": raw, "_passcode": match.group(1) if match else None})
    return found


def _capture_mp4(context, share_url: str, passcode: str | None) -> str:
    page, urls = context.new_page(), []
    page.on("request", lambda r: urls.append(r.url) if "ssrweb.zoom.us" in r.url and ".mp4?" in r.url else None)
    try:
        page.goto(share_url, wait_until="networkidle", timeout=90000)
        if "signin" in page.url:
            raise auth.AuthError("Zoom asked to sign in: run `python scripts/ntu.py login --zoom`.")
        if not is_zoom("https://" + (urlparse(page.url).hostname or "") + "/rec/share/"):
            raise RuntimeError("the share link left Zoom; not entering the passcode")
        box = page.locator("input[type=password]:visible")
        if box.count():
            if not passcode:
                raise RuntimeError("the recording needs a passcode but none was found in the course item")
            box.first.fill(passcode)
            page.keyboard.press("Enter")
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
        page.close()


def _download(context, mp4_url: str, target: Path) -> int:
    session = requests.Session()
    for c in context.cookies():
        if c["domain"].lstrip(".") == "zoom.us" or c["domain"].endswith(".zoom.us"):
            session.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"], secure=c.get("secure", False))
    part = target.with_name(target.name + ".part")
    with session.get(mp4_url, headers={"User-Agent": auth.UA, "Referer": "https://ntu-sg.zoom.us/"}, stream=True, timeout=60) as r:
        r.raise_for_status()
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


def sync(context, items: list[dict], course_dir: Path, data: dict) -> dict:
    found, counts = links(items), {"new": 0, "cached": 0, "failed": 0}
    if not found:
        if data.get("zoom_recordings"):  # every Zoom link was removed from the course
            data["zoom_recordings"] = manifest.merge(data["zoom_recordings"], [], lambda e: e.get("share_url"))
        return counts
    workspace, results = config.workspace(), []
    previous = manifest.index(data.get("zoom_recordings", []), lambda e: e.get("share_url"))
    for link in found:
        passcode, open_url = link.pop("_passcode"), link.pop("_open_url")
        link["has_passcode"] = bool(passcode)
        old = previous.get(link["share_url"])
        if manifest.is_deleted(old):
            continue
        target = config.fit_path(course_dir / "zoom_recordings" / f"{config.safe_name(link['title'], 'zoom_recording')}.mp4")
        if path := manifest.local_file(old, workspace) or (target if target.exists() and target.stat().st_size else None):
            results.append({**link, "status": "cached", "local_path": str(path.relative_to(workspace))})
            counts["cached"] += 1
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            size = _download(context, _capture_mp4(context, open_url, passcode), target)
        except auth.AuthError:
            raise
        except Exception as exc:  # includes Playwright timeouts: one bad recording must not stop the run
            error = config.redact(exc)[:300]
            LOG.error("Zoom recording failed title=%s error=%s", link["title"], error)
            results.append({**link, "status": "failed", "error": error})
            counts["failed"] += 1
            continue
        LOG.info("Downloaded Zoom recording %s bytes=%d", target.name, size)
        results.append({**link, "status": "downloaded", "local_path": str(target.relative_to(workspace)), "bytes": size})
        counts["new"] += 1
    old = [{**e, "share_url": (e.get("share_url") or "").split("?")[0]} for e in data.get("zoom_recordings", [])]
    data["zoom_recordings"] = [{k: v for k, v in e.items() if k != "passcode"}
                               for e in manifest.merge(old, results, lambda e: e.get("share_url"))]
    return counts
