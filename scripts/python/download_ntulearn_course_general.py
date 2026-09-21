from __future__ import annotations

import argparse
import html
import json
import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import browser_cookie3
import requests
from bs4 import BeautifulSoup

WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
NTU_HOST = "https://ntulearn.ntu.edu.sg"
DOWNLOADABLE_MIME_TYPES = {
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/zip",
}

LOGGER = logging.getLogger("download_ntulearn_course_general")


def setup_logging(course_label: str) -> Path:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"download_ntulearn_course_{course_label}.log"
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.FileHandler(log_file, encoding="utf-8"),
            logging.StreamHandler(),
        ],
    )
    return log_file


def safe_name(value: str, fallback: str = "unnamed") -> str:
    name = re.sub(r"[^A-Za-z0-9._() -]+", "_", value or fallback).strip(" ._")
    if name.lower() in {"", "ultradocumentbody"}:
        name = fallback
    return name or "unnamed"


def absolute_url(value: str | None) -> str | None:
    if not value:
        return None
    value = html.unescape(value)
    parsed = urlparse(value)
    if parsed.scheme in {"http", "https"}:
        return value
    if value.startswith("//"):
        return "https:" + value
    return urljoin(NTU_HOST, value)


def api_get(url: str, cookies: Any) -> dict[str, Any]:
    response = requests.get(url, cookies=cookies, timeout=60)
    response.raise_for_status()
    return response.json()


def fetch_children(course_id: str, content_id: str, cookies: Any) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    offset = 0
    limit = 100
    base = f"{NTU_HOST}/learn/api/v1/courses/{course_id}/contents"
    while True:
        url = f"{base}/{content_id}/children?@view=Summary&limit={limit}&offset={offset}"
        data = api_get(url, cookies)
        results.extend(data.get("results", []))
        paging = data.get("paging") or {}
        next_page = paging.get("nextPage")
        if not next_page:
            break
        parsed = urlparse(next_page)
        query = dict(pair.split("=", 1) for pair in parsed.query.split("&") if "=" in pair)
        offset = int(query.get("offset", len(results)))
    return results


def file_meta_from_item(item: dict[str, Any]) -> dict[str, Any] | None:
    detail = item.get("contentDetail") or {}
    file_info = (detail.get("resource/x-bb-file") or {}).get("file") or {}
    if not file_info:
        return None
    return {
        "content_id": item.get("id", ""),
        "title": item.get("title", ""),
        "file_name": file_info.get("fileName") or item.get("title", ""),
        "mime_type": file_info.get("mimeType") or "",
        "file_size": file_info.get("fileSize"),
        "url": absolute_url(file_info.get("permanentUrl") or file_info.get("viewerUrl")),
    }


def embedded_files(item: dict[str, Any]) -> list[dict[str, Any]]:
    body = item.get("body") or {}
    markup = body.get("rawText") or body.get("displayText") or ""
    if not markup:
        return []
    soup = BeautifulSoup(markup, "html.parser")
    files: list[dict[str, Any]] = []
    for anchor in soup.find_all("a"):
        attr = anchor.get("data-bbfile")
        if not attr:
            continue
        try:
            meta = json.loads(html.unescape(attr))
        except json.JSONDecodeError:
            continue
        href = anchor.get("href") or meta.get("viewerUrl") or meta.get("href")
        file_name = meta.get("linkName") or meta.get("displayName") or anchor.get_text(strip=True)
        if not href or not file_name:
            continue
        files.append(
            {
                "content_id": item.get("id", ""),
                "title": file_name,
                "file_name": file_name,
                "mime_type": meta.get("mimeType", ""),
                "file_size": None,
                "url": absolute_url(href),
            }
        )
    return files


def should_download(meta: dict[str, Any]) -> bool:
    # No file-type restriction (2026-09-19): csv/txt/etc. must be downloaded too.
    return bool(meta.get("url"))


def ensure_parent_dir(path: Path) -> None:
    ancestors = [a for a in reversed(path.parents) if a.is_relative_to(WORKSPACE)] + [path]
    for ancestor in ancestors:
        if ancestor.exists() and ancestor.is_file():
            legacy = ancestor.with_name(ancestor.name + ".legacy-file")
            ancestor.rename(legacy)
            LOGGER.warning("Path collision: renamed existing file %s to %s", ancestor, legacy)
    path.mkdir(parents=True, exist_ok=True)


def download_file(meta: dict[str, Any], target: Path, cookies: Any) -> dict[str, Any]:
    if target.exists() and target.stat().st_size > 0:
        return {**meta, "status": "cached", "bytes": target.stat().st_size, "local_path": str(target.relative_to(WORKSPACE))}

    url = meta.get("url")
    if not url:
        return {**meta, "status": "missing_url"}
    download_url = url
    if "/bbcswebdav/" in download_url and "xythos-download=true" not in download_url:
        sep = "&" if "?" in download_url else "?"
        download_url = download_url + sep + "xythos-download=true"

    ensure_parent_dir(target.parent)
    try:
        with requests.get(download_url, cookies=cookies, timeout=180, stream=True) as response:
            response.raise_for_status()
            target_bytes = response.content
    except requests.RequestException as exc:
        LOGGER.error("Download failed url=%s error=%s", url, exc)
        return {**meta, "status": "failed", "error": str(exc)[:300]}

    if not target_bytes:
        return {**meta, "status": "empty"}

    target.write_bytes(target_bytes)
    LOGGER.info("Downloaded %s bytes=%s", target.relative_to(WORKSPACE), len(target_bytes))
    return {**meta, "status": "downloaded", "bytes": len(target_bytes), "local_path": str(target.relative_to(WORKSPACE))}


def lti_meta(item: dict[str, Any]) -> dict[str, Any]:
    handler = item.get("contentHandler") or ""
    detail = item.get("contentDetail") or {}
    payload = detail.get(handler) or {}
    if not payload and detail:
        payload = next(iter(detail.values()), {})
    return {
        "content_id": item.get("id", ""),
        "title": item.get("title", ""),
        "type": handler,
        "url": absolute_url(payload.get("url")),
        "launch_link": absolute_url(payload.get("launchLink")),
        "placement_handle": payload.get("placementHandle") or (payload.get("placement") or {}).get("handle"),
        "description": (payload.get("placement") or {}).get("description", ""),
    }


def collect_resources(
    course_id: str,
    content_id: str,
    cookies: Any,
    path_parts: list[str],
    resources: list[dict[str, Any]],
    seen_ids: set[str],
) -> None:
    if content_id in seen_ids:
        return
    seen_ids.add(content_id)

    for item in fetch_children(course_id, content_id, cookies):
        handler = item.get("contentHandler") or ""
        item_title = item.get("title") or "unnamed"
        current_path = path_parts + [safe_name(item_title)]

        if handler == "resource/x-bb-file":
            meta = file_meta_from_item(item)
            if meta:
                meta["folder"] = "/".join(path_parts)
                resources.append({"kind": "file", **meta})
            continue

        if handler == "resource/x-bb-document":
            for meta in embedded_files(item):
                meta["folder"] = "/".join(path_parts)
                resources.append({"kind": "file", **meta})
            continue

        if handler in {"resource/x-bb-blti-link", "resource/x-bb-bltiplacement-NewUCVGalleryLTI_1_1"}:
            resources.append({"kind": "lti", **lti_meta(item), "folder": "/".join(path_parts)})
            continue

        if handler in {"resource/x-bb-folder", "resource/x-bb-lesson"} or item.get("hasChildren"):
            collect_resources(course_id, item["id"], cookies, current_path, resources, seen_ids)


def main() -> None:
    parser = argparse.ArgumentParser(description="Download NTULearn course files.")
    parser.add_argument("--course-id", required=True)
    parser.add_argument("--label", required=True)
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    setup_logging(args.label)
    data_dir = WORKSPACE / args.out_dir
    manifest_path = data_dir / "course_manifest.json"
    data_dir.mkdir(parents=True, exist_ok=True)
    LOGGER.info("Start course=%s label=%s out=%s", args.course_id, args.label, data_dir)

    cookies = browser_cookie3.chrome(domain_name="ntulearn.ntu.edu.sg")
    resources: list[dict[str, Any]] = []
    collect_resources(args.course_id, "ROOT", cookies, [], resources, set())

    file_resources = [item for item in resources if item.get("kind") == "file"]
    lti_resources = [item for item in resources if item.get("kind") == "lti"]
    LOGGER.info("Found resources files=%s lti=%s", len(file_resources), len(lti_resources))

    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["course_id"] = args.course_id
    manifest["course_label"] = args.label
    manifest["files"] = []
    manifest["videos"] = lti_resources
    manifest["downloadable_count"] = 0
    manifest["downloaded_count"] = 0
    manifest["failed_count"] = 0

    for meta in file_resources:
        if not should_download(meta):
            manifest["files"].append({**meta, "status": "skipped"})
            continue
        manifest["downloadable_count"] += 1
        path_parts = [safe_name(part) for part in meta.get("folder", "").split("/") if part]
        file_name = safe_name(meta.get("file_name") or meta.get("title") or "file")
        target = data_dir.joinpath(*path_parts) / file_name
        result = download_file(meta, target, cookies)
        manifest["files"].append(result)
        if result.get("status") in {"downloaded", "cached"}:
            manifest["downloaded_count"] += 1
        elif result.get("status") in {"failed", "invalid_signature", "empty"}:
            manifest["failed_count"] += 1

    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    LOGGER.info(
        "Finished files=%s downloaded=%s failed=%s manifest=%s",
        len(file_resources),
        manifest["downloaded_count"],
        manifest["failed_count"],
        manifest_path.relative_to(WORKSPACE),
    )


if __name__ == "__main__":
    main()
