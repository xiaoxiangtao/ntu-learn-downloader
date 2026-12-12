"""Course files: attachments (``x-bb-file``) and files embedded in document pages, of any type."""
from __future__ import annotations

import html
import json
import logging
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from . import blackboard, config, manifest

LOG = logging.getLogger("files")


def key(entry: dict) -> str | None:
    if not entry.get("content_id") or not entry.get("file_name"):  # cannot be matched reliably: kept as is
        return None
    return f"{entry.get('content_id')}|{entry.get('file_name')}"


def _attachment(item: dict) -> dict | None:
    info = (blackboard.detail(item) or {}).get("file") or {}
    if not info:
        return None
    return {"content_id": item.get("id", ""), "title": item.get("title", ""),
            "file_name": info.get("fileName") or item.get("title", ""), "mime_type": info.get("mimeType") or "",
            "file_size": info.get("fileSize"), "url": blackboard.absolute_url(info.get("permanentUrl") or info.get("viewerUrl"))}


def _embedded(item: dict) -> list[dict]:
    found = []
    for anchor in BeautifulSoup(blackboard.body_html(item), "html.parser").find_all("a"):
        try:
            meta = json.loads(html.unescape(anchor.get("data-bbfile") or ""))
        except json.JSONDecodeError:
            continue
        href = anchor.get("href") or meta.get("viewerUrl") or meta.get("href")
        name = meta.get("linkName") or meta.get("displayName") or anchor.get_text(strip=True)
        if href and name:
            found.append({"content_id": item.get("id", ""), "title": name, "file_name": name,
                          "mime_type": meta.get("mimeType", ""), "file_size": None, "url": blackboard.absolute_url(href)})
    return found


def discover(items: list[dict]) -> list[dict]:
    files = []
    for item in items:
        handler = item.get("contentHandler")
        found = [_attachment(item)] if handler == "resource/x-bb-file" else _embedded(item) if handler == "resource/x-bb-document" else []
        files += [{**f, "folder": "/".join(config.safe_name(p) for p in item["_path"])} for f in found if f]
    return files


def _make_parent(path: Path, root: Path) -> None:
    """Create the folder, moving aside any older *file* that occupies a folder name we now need."""
    for ancestor in [a for a in reversed(path.parents) if a.is_relative_to(root)] + [path]:
        if ancestor.is_file():
            ancestor.rename(ancestor.with_name(ancestor.name + ".legacy-file"))
            LOG.warning("Path collision: renamed existing file %s", ancestor)
    path.mkdir(parents=True, exist_ok=True)


SIGN_IN_HOSTS = ("login.microsoftonline.com", "sts.ntu.edu.sg")
RESERVED = {"course_manifest.json", "course_pages.md", "videos", "media_gallery", "zoom_recordings", ".manifest-backups"}
MAX_REDIRECTS = 10


def _get(session, url: str):
    """GET that follows redirects itself, so the session is never sent to a non-HTTPS hop."""
    for _ in range(MAX_REDIRECTS):
        if urlparse(url).scheme != "https":
            raise RuntimeError("refusing to send the NTULearn session over a non-HTTPS link")
        response = session.get(url, timeout=180, stream=True, allow_redirects=False)
        if not response.is_redirect:
            return response
        url = urljoin(response.url, session.get_redirect_target(response))  # decoded like requests' own redirects
        response.close()
    raise RuntimeError("too many redirects")


def _check_response(response, file_name: str) -> None:
    final = urlparse(response.url)
    if final.hostname in SIGN_IN_HOSTS or "/webapps/login" in final.path or "/auth-saml/" in final.path:
        raise config.AuthError("NTULearn sent a file download to its sign-in page: the session expired during the run. "
                               "Run `python scripts/ntu.py update` again, or `login` first if it keeps happening.")
    # A web page where a non-HTML file was expected is an error page, not the file: fail this file only.
    if response.headers.get("Content-Type", "").lower().startswith("text/html") and not file_name.lower().endswith((".html", ".htm")):
        raise RuntimeError("server returned a web page instead of the file")


def _download(session, url: str, target: Path, root: Path, file_name: str) -> int:
    if "/bbcswebdav/" in url and "xythos-download=true" not in url:
        url += ("&" if "?" in url else "?") + "xythos-download=true"
    _make_parent(target.parent, root)
    part = manifest.temp_beside(target)
    with _get(session, url) as response:
        response.raise_for_status()
        _check_response(response, file_name)
        with open(part, "wb") as handle:
            for chunk in response.iter_content(1 << 20):
                handle.write(chunk)
    if part.stat().st_size == 0:
        part.unlink()
        raise RuntimeError("empty response")
    part.replace(target)
    return target.stat().st_size


def _target(course_dir: Path, meta: dict, owned: dict) -> Path:
    """Deterministic path; another resource already owning that name makes this one get its id appended."""
    folder = course_dir.joinpath(*[p for p in meta["folder"].split("/") if p])
    name = config.safe_name(meta["file_name"] or meta["title"], "file")
    tag = config.safe_name(meta.get("content_id", "")) or "dup"
    if folder == course_dir and name.lower() in RESERVED:
        name = f"{Path(name).stem} ({tag}){Path(name).suffix}"
    return manifest.claim(folder / name, key(meta), tag, owned)


def sync(session, items: list[dict], course_dir: Path, data: dict) -> dict:
    workspace = config.workspace()
    previous = manifest.index(data.get("files", []), key)
    owned = manifest.owners(data.get("files", []), key, workspace)
    results, counts = [], {"new": 0, "cached": 0, "failed": 0}
    for meta in discover(items):
        old = previous.get(key(meta))
        if manifest.is_deleted(old):
            continue
        path = manifest.local_file(old, workspace, owned, key(meta))
        if not path:
            target = _target(course_dir, meta, owned)
            path = manifest.existing(target)
        if path:
            results.append({**meta, "status": "cached", "bytes": path.stat().st_size, "local_path": config.stored_path(path)})
            counts["cached"] += 1
            continue
        if not meta.get("url"):
            LOG.error("No download link for file=%s", meta["file_name"])
            results.append({**meta, "status": "missing_url"})
            counts["failed"] += 1
            continue
        try:
            size = _download(session, meta["url"], target, course_dir, meta["file_name"] or "")
        except (requests.RequestException, OSError, RuntimeError, KeyError) as exc:
            if isinstance(exc, config.AuthError):
                raise
            error = config.redact(exc)[:300]
            LOG.error("Download failed file=%s error=%s", meta["file_name"], error)
            results.append({**meta, "status": "failed", "error": error})
            counts["failed"] += 1
            continue
        LOG.info("Downloaded %s bytes=%d", config.stored_path(target), size)
        results.append({**meta, "status": "downloaded", "bytes": size, "local_path": config.stored_path(target)})
        counts["new"] += 1
    data["files"] = manifest.merge(data.get("files", []), results, key)
    return counts
