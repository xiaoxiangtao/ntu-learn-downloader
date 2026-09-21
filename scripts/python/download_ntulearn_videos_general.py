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

import browser_cookie3
import imageio_ffmpeg
from playwright.sync_api import sync_playwright

WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
FFMPEG = Path(imageio_ffmpeg.get_ffmpeg_exe())

LOGGER = logging.getLogger("download_ntulearn_videos_general")


def setup_logging(course_label: str) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"download_ntulearn_videos_{course_label}.log"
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
            item: dict[str, Any] = {
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain,
                "path": cookie.path,
            }
            if cookie.secure:
                item["secure"] = True
            if cookie.expires:
                item["expires"] = int(cookie.expires)
            cookies.append(item)
    return cookies


def load_videos(manifest_path: Path) -> list[dict[str, Any]]:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    videos = []
    for item in manifest.get("videos", []):
        launch_link = item.get("launch_link")
        title = item.get("title", "")
        if not launch_link or "content_id=" not in launch_link:
            continue
        if title.lower().startswith("media gallery"):
            continue
        videos.append(item)
    return videos


def capture_m3u8(launch_link: str) -> str | None:
    captured: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context(accept_downloads=True)
        context.add_cookies(chrome_cookies())
        page = context.new_page()
        page.on(
            "request",
            lambda request: captured.append(request.url)
            if ("playManifest" in request.url or "serveFlavor" in request.url)
            and ".m3u8" in request.url
            and "caption" not in request.url.lower()
            else None,
        )
        page.goto(launch_link, wait_until="domcontentloaded", timeout=60000)
        for _ in range(45):
            page.wait_for_timeout(1000)
            if captured:
                break
        browser.close()

    master = next((url for url in captured if "playManifest" in url), None)
    if master:
        return master
    return captured[0] if captured else None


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
    command = [
        str(FFMPEG),
        "-y",
        "-i",
        str(source),
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        str(target),
    ]
    completed = subprocess.run(command, capture_output=True, text=True, timeout=7200)
    if completed.returncode != 0 or not target.exists() or target.stat().st_size == 0:
        LOGGER.error("ffmpeg failed file=%s stderr=%s", source.name, completed.stderr[-800:])
        target.unlink(missing_ok=True)
        return False
    os.replace(target, source)
    return True


def update_manifest(manifest_path: Path, results: list[dict[str, Any]]) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["videos"] = results
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser(description="Download NTULearn course videos.")
    parser.add_argument("--course-id", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    setup_logging(args.label)
    data_dir = WORKSPACE / args.out_dir
    video_dir = data_dir / "videos"
    manifest_path = data_dir / "course_manifest.json"
    video_dir.mkdir(parents=True, exist_ok=True)
    LOGGER.info("Start course=%s label=%s out=%s", args.course_id, args.label, data_dir)

    videos = load_videos(manifest_path)
    LOGGER.info("Found videos=%s", len(videos))
    results: list[dict[str, Any]] = []
    for index, video in enumerate(videos, start=1):
        title = video.get("title", f"video_{index}")
        target = video_dir / f"{safe_name(title)}.mp4"
        if target.exists() and target.stat().st_size > 0:
            LOGGER.info("Cached title=%s", title)
            results.append(
                {
                    **video,
                    "status": "cached",
                    "local_path": str(target.relative_to(WORKSPACE)),
                    "bytes": target.stat().st_size,
                }
            )
            continue
        LOGGER.info("Processing %s/%s title=%s", index, len(videos), title)
        m3u8_url = capture_m3u8(video.get("launch_link"))
        if not m3u8_url:
            LOGGER.error("No HLS manifest captured title=%s", title)
            results.append({**video, "status": "no_hls_manifest"})
            continue
        LOGGER.info("Captured HLS manifest title=%s", title)
        if not download_hls(m3u8_url, target):
            results.append({**video, "status": "failed_download"})
            continue
        if not convert_to_mp4(target):
            results.append({**video, "status": "failed_convert"})
            continue
        results.append(
            {
                **video,
                "status": "downloaded",
                "local_path": str(target.relative_to(WORKSPACE)),
                "bytes": target.stat().st_size,
            }
        )
        LOGGER.info("Downloaded title=%s bytes=%s", title, target.stat().st_size)

    update_manifest(manifest_path, results)
    downloaded = sum(1 for item in results if item.get("status") in {"downloaded", "cached"})
    failed = sum(1 for item in results if item.get("status") not in {"downloaded", "cached"})
    LOGGER.info("Finished videos=%s downloaded=%s failed=%s", len(results), downloaded, failed)


if __name__ == "__main__":
    main()
