"""Text written directly in Blackboard document pages (syllabus, assessment, schedule...).

The file downloader only keeps attachments, so this text would otherwise be lost. All non-empty
page bodies of a course are exported to ``course_pages.md`` in the course folder; the file is
regenerated on every run and only rewritten when its content changed.
"""
from __future__ import annotations

import logging
from pathlib import Path

from bs4 import BeautifulSoup

from . import blackboard

LOG = logging.getLogger("pages")
FILE_NAME = "course_pages.md"


def sync(items: list[dict], course_dir: Path, label: str) -> dict:
    sections = []
    for item in items:
        if item.get("contentHandler") != "resource/x-bb-document":
            continue
        text = BeautifulSoup(blackboard.body_html(item), "html.parser").get_text("\n", strip=True)
        if text:
            sections.append(f"## {' > '.join(item['_path'] + [item.get('title', '')])}\n\n{text}\n")
    target = course_dir / FILE_NAME
    if not sections:
        return {"pages": 0, "changed": False}
    content = f"# {label}: course page text (exported from NTULearn)\n\n" + "\n".join(sections)
    changed = not target.exists() or target.read_text(encoding="utf-8") != content
    if changed:
        target.write_text(content, encoding="utf-8")
        LOG.info("Wrote %d page(s) to %s", len(sections), target)
    return {"pages": len(sections), "changed": changed}
