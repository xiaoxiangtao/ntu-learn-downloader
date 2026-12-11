"""Kaltura recordings: single LTI video links and Media Gallery channels.

Both play as HLS behind a Kaltura session that only exists after following the course's LTI launch
in the same browser context. The player's ``playManifest`` request is captured and handed to yt-dlp,
then remuxed to MP4 with the ffmpeg bundled by imageio-ffmpeg (no system ffmpeg needed).
Media Gallery entries are recognised by their LTI placement type, not by title: CA6001's, for
example, is called "Recorded Lectures".
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlparse

import imageio_ffmpeg

from . import blackboard, config, manifest

LOG = logging.getLogger("videos")
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
KALTURA = "https://ntulearnv1.ntu.edu.sg"
VIDEO_LINK = "resource/x-bb-blti-link"
GALLERY = "NewUCVGalleryLTI"


def lti_entries(items: list[dict]) -> list[dict]:
    out = []
    for item in items:
        handler = item.get("contentHandler") or ""
        if handler != VIDEO_LINK and GALLERY not in handler:
            continue
        payload = blackboard.detail(item)
        out.append({"content_id": item.get("id", ""), "title": item.get("title", ""), "type": handler,
                    "launch_link": blackboard.absolute_url(payload.get("launchLink")),
                    "url": blackboard.absolute_url(payload.get("url")),
                    "folder": "/".join(item["_path"]), "gallery": GALLERY in handler})
    return out


def capture_hls(context, url: str, wait_s: int = 45) -> str | None:
    captured: list[str] = []
    page = context.new_page()
    page.on("request", lambda r: captured.append(r.url) if (".m3u8" in r.url and ("playManifest" in r.url or "serveFlavor" in r.url)
                                                            and "caption" not in r.url.lower()) else None)
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        for _ in range(wait_s):
            if captured:
                break
            page.wait_for_timeout(1000)
    except Exception as exc:  # navigation timeout/crash: report this video, keep the run going
        LOG.warning("Player page failed url=%s error=%s", config.redact(url), config.redact(exc)[:200])
    finally:
        page.close()
    return next((u for u in captured if "playManifest" in u), captured[0] if captured else None)


def download_hls(m3u8: str, target: Path) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONUTF8": "1"}
    raw, remuxed = target.with_name(target.stem + ".download.mp4"), target.with_name(target.stem + ".remux.mp4")
    try:
        run = subprocess.run([sys.executable, "-m", "yt_dlp", "--no-progress", "--ffmpeg-location", FFMPEG, "--add-header",
                              f"Referer:{KALTURA}/", "-o", str(raw), m3u8], capture_output=True, text=True, env=env, timeout=7200)
        if run.returncode or not raw.exists():
            raise RuntimeError(f"yt-dlp failed: {config.redact(run.stderr[-500:])}")
        remux = subprocess.run([FFMPEG, "-y", "-loglevel", "error", "-i", str(raw), "-c", "copy", "-bsf:a", "aac_adtstoasc", str(remuxed)],
                               capture_output=True, text=True, timeout=7200)
        if remux.returncode or not remuxed.exists() or not remuxed.stat().st_size:
            raise RuntimeError(f"ffmpeg remux failed: {remux.stderr[-300:]}")
        remuxed.replace(target)  # the final name only ever holds a complete file
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"{Path(exc.cmd[0]).name} timed out after {exc.timeout:.0f}s") from None
    finally:
        for leftover in (raw, remuxed, raw.with_name(raw.name + ".part")):
            leftover.unlink(missing_ok=True)


def _fetch(context, entry: dict, page_url: str, target: Path, workspace: Path) -> dict:
    m3u8 = capture_hls(context, page_url)
    if not m3u8:
        LOG.warning("No video stream found title=%s (not a video, or the player changed)", entry["title"])
        return {**entry, "status": "no_hls_manifest"}
    try:
        download_hls(m3u8, target)
    except (RuntimeError, OSError) as exc:
        error = config.redact(exc)[:300]
        LOG.error("Video failed title=%s error=%s", entry["title"], error)
        return {**entry, "status": "failed_download", "error": error}
    LOG.info("Downloaded video %s bytes=%d", target.name, target.stat().st_size)
    return {**entry, "status": "downloaded", "local_path": str(target.relative_to(workspace)), "bytes": target.stat().st_size}


def _target(folder: Path, title: str, ident: str, claimed: set) -> Path:
    """Two recordings with the same title get the second one's id appended instead of sharing a file."""
    path = folder / f"{config.safe_name(title, 'video')}.mp4"
    if str(path).lower() in claimed:
        path = folder / f"{config.safe_name(title, 'video')} ({config.safe_name(ident)}).mp4"
    path = config.fit_path(path)
    claimed.add(str(path).lower())
    return path


def _cached(entry: dict, old: dict | None, target: Path, workspace: Path) -> dict | None:
    if path := manifest.local_file(old, workspace) or (target if target.is_file() and target.stat().st_size else None):
        return {**entry, "status": "cached", "local_path": str(path.relative_to(workspace)), "bytes": path.stat().st_size}
    return None


def _tally(results: list[dict], counts: dict) -> None:
    for r in results:
        counts[{"downloaded": "new", "cached": "cached"}.get(r["status"], "failed")] += 1


def sync_videos(context, entries: list[dict], course_dir: Path, data: dict) -> dict:
    workspace, counts, results = config.workspace(), {"new": 0, "cached": 0, "failed": 0}, []
    previous = manifest.index(data.get("videos", []), lambda e: e.get("content_id"))
    claimed = set()
    for entry in (e for e in entries if not e["gallery"] and e.get("launch_link")):
        old = previous.get(entry["content_id"])
        if manifest.is_deleted(old):
            continue
        target = _target(course_dir / "videos", entry["title"], entry["content_id"], claimed)
        results.append(_cached(entry, old, target, workspace) or _fetch(context, entry, entry["launch_link"], target, workspace))
    _tally(results, counts)
    # Older manifests list the Media Gallery launcher here as if it were a video: keep it untouched.
    launchers = [e for e in data.get("videos", []) if GALLERY in (e.get("type") or "")]
    old = [e for e in data.get("videos", []) if e not in launchers]
    data["videos"] = manifest.merge(old, results, lambda e: e.get("content_id")) + launchers
    return counts


def _channel_url(context, launch_link: str) -> str | None:
    """Follow the gallery's LTI launch; the Kaltura channel page shows up as the page or one of its frames."""
    page = context.new_page()
    try:
        page.goto(launch_link, wait_until="domcontentloaded", timeout=60000)
        for _ in range(30):
            for url in [page.url] + [f.url for f in page.frames]:
                if urlparse(url).netloc.endswith("ntulearnv1.ntu.edu.sg") and "/channel/" in url:
                    return url.split("?")[0]
            page.wait_for_timeout(1000)
    finally:
        page.close()
    return None


def _gallery_items(context, channel_url: str) -> list[dict]:
    page = context.new_page()
    try:
        page.goto(channel_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(8000)
        for _ in range(10):  # channels lazy-load more entries as you scroll
            before = page.locator("a.item_link").count()
            page.mouse.wheel(0, 20000)
            page.wait_for_timeout(1500)
            if page.locator("a.item_link").count() == before:
                break
        anchors = page.locator("a.item_link").evaluate_all("els => els.map(e => ({text: (e.innerText || '').trim().replace(/\\s+/g, ' '), href: e.href}))")
    finally:
        page.close()
    items = {}
    for a in anchors:
        parts = [p for p in urlparse(a.get("href", "")).path.split("/") if p]
        if len(parts) >= 4 and parts[-3] == "t":
            title = re.sub(r"\s+\d+ of \d+$", "", a.get("text", "")).strip()
            items[parts[-2]] = title or parts[-2]
    return [{"entry_id": k, "title": v, "media_url": f"{KALTURA}/media/t/{k}/"} for k, v in items.items()]


def sync_gallery(context, entries: list[dict], course_dir: Path, data: dict, channel_override: str | None = None) -> dict:
    workspace, counts = config.workspace(), {"new": 0, "cached": 0, "failed": 0}
    galleries = [e for e in entries if e["gallery"] and e.get("launch_link")]
    if not galleries:
        if data.get("media_gallery"):  # the course no longer links a gallery: its recordings are no longer online
            data["media_gallery"] = manifest.merge(data["media_gallery"], [], lambda e: e.get("entry_id"))
        return counts
    previous = manifest.index(data.get("media_gallery", []), lambda e: e.get("entry_id"))
    results, claimed = [], set()
    for gallery in galleries:
        # Always follow the launch: besides revealing the channel it establishes the Kaltura session.
        try:
            discovered = _channel_url(context, gallery["launch_link"])
        except Exception as exc:  # the launch also creates the Kaltura session, so a manual URL may still fail
            LOG.warning("Media Gallery launch failed title=%s error=%s", gallery["title"], config.redact(exc)[:200])
            discovered = None
        channel = channel_override or discovered or data.get("media_gallery_channel")
        if not channel:
            LOG.error("Could not find the Media Gallery channel behind %r; pass --gallery-url", gallery["title"])
            counts["failed"] += 1
            continue
        data["media_gallery_channel"] = channel
        try:
            listed = _gallery_items(context, channel)
        except Exception as exc:
            LOG.error("Media Gallery page failed channel=%s error=%s", channel, config.redact(exc)[:200])
            listed = []
        LOG.info("Media Gallery %s: %d entries", channel, len(listed))
        if not listed:
            LOG.warning("Gallery parsed to 0 entries (usually an expired session, rarely a truly empty gallery); manifest left untouched")
            counts["failed"] += 1
            continue
        for item in listed:
            old = previous.get(item["entry_id"])
            if manifest.is_deleted(old):
                continue
            target = _target(course_dir / "media_gallery", item["title"], item["entry_id"], claimed)
            results.append(_cached(item, old, target, workspace)
                           or _fetch(context, item, f"{item['media_url']}?entry_id={item['entry_id']}", target, workspace))
    _tally(results, counts)
    if results:
        data["media_gallery"] = manifest.merge(data.get("media_gallery", []), results, lambda e: e.get("entry_id"))
    return counts
