"""Blackboard Ultra REST access: the user's courses and one full walk of a course's content tree.

The walk is done once per course per run and shared by every downloader (files, videos, Zoom,
pages), so a course costs one tree traversal no matter how many kinds of material it has.
"""
from __future__ import annotations

import html
import logging
from urllib.parse import urljoin, urlparse, parse_qs

from bs4 import BeautifulSoup

from .auth import NTU

LOG = logging.getLogger("blackboard")
FOLDER_TYPES = {"resource/x-bb-folder", "resource/x-bb-lesson"}


def absolute_url(value: str | None) -> str | None:
    if not value:
        return None
    value = html.unescape(value)
    if urlparse(value).scheme in {"http", "https"}:
        return value
    return "https:" + value if value.startswith("//") else urljoin(NTU, value)


def get_json(session, url: str) -> dict:
    response = session.get(url, timeout=60)
    response.raise_for_status()
    return response.json()


def my_courses(session, user_id: str) -> list[dict]:
    url = f"{NTU}/learn/api/v1/users/{user_id}/memberships?expand=course&includeCount=true&limit=200"
    courses = []
    while url:
        data = get_json(session, url)
        for m in data.get("results", []):
            c = m.get("course") or {}
            courses.append({"id": c.get("id"), "code": c.get("courseId"), "label": c.get("name") or c.get("courseId"),
                            "available": c.get("isAvailable"), "role": m.get("courseRoleId"),
                            "last_access": m.get("lastAccessDate")})
        nxt = (data.get("paging") or {}).get("nextPage")
        url = absolute_url(nxt) if nxt else None
    return courses


def course_info(session, course_id: str) -> dict:
    return get_json(session, f"{NTU}/learn/api/public/v3/courses/{course_id}")


def _children(session, course_id: str, content_id: str) -> list[dict]:
    results, offset = [], 0
    base = f"{NTU}/learn/api/v1/courses/{course_id}/contents/{content_id}/children"
    while True:
        data = get_json(session, f"{base}?@view=Summary&limit=100&offset={offset}")
        results.extend(data.get("results", []))
        nxt = (data.get("paging") or {}).get("nextPage")
        if not nxt:
            return results
        offset = int(parse_qs(urlparse(nxt).query).get("offset", [len(results)])[0])


def walk(session, course_id: str) -> list[dict]:
    """Every content item of the course, each with ``_path``: the folder titles above it."""
    items, seen = [], set()

    def visit(content_id: str, path: list[str]) -> None:
        if content_id in seen:
            return
        seen.add(content_id)
        for item in _children(session, course_id, content_id):
            item["_path"] = path
            items.append(item)
            if item.get("contentHandler") in FOLDER_TYPES or item.get("hasChildren"):
                visit(item["id"], path + [item.get("title") or "unnamed"])

    visit("ROOT", [])
    LOG.info("course=%s content items=%d", course_id, len(items))
    return items


def body_html(item: dict) -> str:
    body = item.get("body") or ""
    if isinstance(body, dict):
        body = body.get("rawText") or body.get("displayText") or ""
    return body


def text_of(item: dict) -> str:
    parts = [body_html(item), item.get("description") or ""]
    return BeautifulSoup(" ".join(p for p in parts if isinstance(p, str)), "html.parser").get_text(" ", strip=True)


def detail(item: dict) -> dict:
    """The handler-specific payload (file info, LTI launch link, external URL...)."""
    handler = item.get("contentHandler") or ""
    payload = (item.get("contentDetail") or {}).get(handler)
    if payload is None and item.get("contentDetail"):
        payload = next(iter(item["contentDetail"].values()), {})
    return payload or {}
