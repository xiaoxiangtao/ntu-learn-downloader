from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import browser_cookie3
import imageio_ffmpeg
from playwright.sync_api import sync_playwright

FFMPEG = Path(imageio_ffmpeg.get_ffmpeg_exe())
LOGGER = logging.getLogger("download_media_gallery")


def setup_logging(label: str) -> Path:
    log_dir = Path.cwd() / "log"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"download_ntulearn_media_gallery_{label}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    return log_file


def safe_name(value: str, fallback: str = "video") -> str:
    name = re.sub(r"[^A-Za-z0-9._() -]+", "_", value or fallback).strip(" ._")
    return name or fallback


def chrome_cookies() -> list[dict[str, Any]]:
    cookies: list[dict[str, Any]] = []
    for domain in ["ntulearn.ntu.edu.sg", "ntulearnv1.ntu.edu.sg", ".ntu.edu.sg"]:
        for cookie in browser_cookie3.chrome(domain_name=domain):
            item: dict[str, Any] = {"name": cookie.name, "value": cookie.value, "domain": cookie.domain, "path": cookie.path}
            if cookie.secure:
                item["secure"] = True
            if cookie.expires:
                item["expires"] = int(cookie.expires)
            cookies.append(item)
    return cookies


def parse_gallery(page, gallery_url: str) -> list[dict[str, str]]:
    items: dict[str, str] = {}
    page.goto(gallery_url, wait_until="domcontentloaded", timeout=60000)
    page.wait_for_timeout(10000)
    anchors = page.locator("a.item_link").evaluate_all(
        "els => els.map(e => ({text: (e.innerText || '').trim().replace(/\\s+/g, ' '), href: e.href}))"
    )

    for anchor in anchors:
        href = anchor.get("href", "")
        if "/media/t/" not in href:
            continue
        parsed = urlparse(href)
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) < 4 or parts[-3] != "t":
            continue
        entry_id = parts[-2]
        title = anchor.get("text", "").strip() or entry_id
        title = re.sub(r"\s+\d+ of \d+$", "", title).strip()
        items[entry_id] = title or entry_id
    return [{"entry_id": key, "title": value, "media_url": f"https://ntulearnv1.ntu.edu.sg/media/t/{key}/"} for key, value in items.items()]


def capture_m3u8(context, media_url: str) -> str | None:
    captured: list[str] = []
    page = context.new_page()
    page.on(
        "request",
        lambda request: captured.append(request.url)
        if ("playManifest" in request.url or "serveFlavor" in request.url)
        and ".m3u8" in request.url
        and "caption" not in request.url.lower()
        else None,
    )
    page.goto(media_url, wait_until="domcontentloaded", timeout=60000)
    for _ in range(45):
        page.wait_for_timeout(1000)
        if captured:
            break
    page.close()
    master = next((url for url in captured if "playManifest" in url), None)
    return master or (captured[0] if captured else None)


def download_hls(m3u8_url: str, target: Path) -> bool:
    target.parent.mkdir(parents=True, exist_ok=True)
    command = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-progress",
        "--newline",
        "--add-header",
        "Referer:https://ntulearnv1.ntu.edu.sg/",
        "-o",
        str(target),
        m3u8_url,
    ]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=7200)
    if completed.returncode != 0:
        LOGGER.error("yt-dlp failed stderr=%s", completed.stderr[-800:])
        return False
    return target.exists() and target.stat().st_size > 0


def convert_to_mp4(source: Path) -> bool:
    target = source.with_name(source.stem + ".converted.mp4")
    command = [str(FFMPEG), "-y", "-i", str(source), "-c", "copy", "-bsf:a", "aac_adtstoasc", str(target)]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=7200)
    if completed.returncode != 0 or not target.exists() or target.stat().st_size == 0:
        target.unlink(missing_ok=True)
        return False
    os.replace(target, source)
    return True


def load_manifest(manifest_path: Path) -> dict[str, Any]:
    if manifest_path.exists():
        return json.loads(manifest_path.read_text(encoding="utf-8"))
    return {"files": [], "videos": [], "media_gallery": []}


def main() -> None:
    parser = argparse.ArgumentParser(description="Download NTULearn Media Gallery videos incrementally.")
    parser.add_argument("--label", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--gallery-url", required=True)
    parser.add_argument("--lti-launch-url", default=None, help="Course LTI launchPlacement URL to establish a Kaltura session before visiting --gallery-url")
    args = parser.parse_args()

    setup_logging(args.label)
    data_dir = Path.cwd() / args.out_dir
    gallery_dir = data_dir / "media_gallery"
    manifest_path = data_dir / "course_manifest.json"
    gallery_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_manifest(manifest_path)
    existing = {item.get("entry_id"): item for item in manifest.get("media_gallery", []) if item.get("status") == "downloaded" and item.get("local_path")}

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context()
        context.add_cookies(chrome_cookies())
        if args.lti_launch_url:
            # A direct visit to the Kaltura channel/media URLs returns "Access Denied" unless a
            # Kaltura session was first established via the course's LTI launch redirect. That
            # session lives in this browser context, so every subsequent page in this context
            # (gallery listing and each per-video HLS capture) reuses it.
            launch_page = context.new_page()
            launch_page.goto(args.lti_launch_url, wait_until="domcontentloaded", timeout=60000)
            launch_page.wait_for_timeout(6000)
            launch_page.close()

        gallery_page = context.new_page()
        items = parse_gallery(gallery_page, args.gallery_url)
        gallery_page.close()
        LOGGER.info("Found media_gallery items=%s", len(items))
        if not items and manifest.get("media_gallery"):
            LOGGER.warning("No gallery items parsed; keeping existing entries untouched.")
            browser.close()
            return

        results: list[dict[str, Any]] = []
        for item in items:
            target = gallery_dir / f"{safe_name(item['title'])}.mp4"
            existing_item = existing.get(item["entry_id"])
            if existing_item and Path(existing_item.get("local_path", "")).exists():
                results.append({**existing_item, "status": "cached"})
                continue
            if target.exists() and target.stat().st_size > 0:
                results.append({**item, "status": "cached", "local_path": str(target.relative_to(Path.cwd())), "bytes": target.stat().st_size})
                continue
            m3u8_url = capture_m3u8(context, item["media_url"] + f"/?entry_id={item['entry_id']}")
            if not m3u8_url:
                results.append({**item, "status": "no_hls_manifest"})
                continue
            if not download_hls(m3u8_url, target):
                results.append({**item, "status": "failed_download"})
                continue
            if not convert_to_mp4(target):
                results.append({**item, "status": "failed_convert"})
                continue
            results.append({**item, "status": "downloaded", "local_path": str(target.relative_to(Path.cwd())), "bytes": target.stat().st_size})

        browser.close()

    manifest["media_gallery"] = results
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    LOGGER.info("Finished media_gallery=%s", len(results))


if __name__ == "__main__":
    main()
