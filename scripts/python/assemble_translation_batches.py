"""Assemble reviewed translation batches and chapter data into learning JSON."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any


WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"


def setup_logging() -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("assemble_translation_batches")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / "assemble_translation_batches.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def load_nonempty_segments(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    segments = [item for item in data.get("segments", []) if item.get("text", "").strip()]
    if not segments:
        raise ValueError("transcript has no non-empty Whisper segments")
    return segments


def assemble_translations(paths: list[Path], expected_count: int) -> list[str]:
    translations: list[str] = []
    expected_start = 0
    for path in paths:
        data = json.loads(path.read_text(encoding="utf-8"))
        start, end, values = data.get("start_index"), data.get("end_index"), data.get("translations")
        if start != expected_start or not isinstance(end, int) or end < start:
            raise ValueError(f"translation batch is not contiguous: {path}")
        if not isinstance(values, list) or len(values) != end - start + 1 or not all(isinstance(item, str) and item.strip() for item in values):
            raise ValueError(f"translation batch has missing or empty entries: {path}")
        translations.extend(item.strip() for item in values)
        expected_start = end + 1
    if expected_start != expected_count:
        raise ValueError(f"translation batches cover 0-{expected_start - 1}, expected 0-{expected_count - 1}")
    return translations


def validate_chapters(chapters: Any, segment_count: int) -> list[dict[str, Any]]:
    required = {"start_index", "end_index", "title_en", "title_zh", "summary_en", "summary_zh"}
    if not isinstance(chapters, list) or not chapters:
        raise ValueError("chapters must be a non-empty list")
    expected = 0
    for chapter in chapters:
        if not isinstance(chapter, dict) or not required.issubset(chapter):
            raise ValueError("chapter is missing required fields")
        start, end = chapter["start_index"], chapter["end_index"]
        if not isinstance(start, int) or not isinstance(end, int) or start != expected or end < start or end >= segment_count:
            raise ValueError("chapter ranges must be contiguous and cover valid segment indices")
        expected = end + 1
    if expected != segment_count:
        raise ValueError("chapter ranges do not cover all segments")
    return chapters


def main() -> None:
    parser = argparse.ArgumentParser(description="Assemble reviewed translation batches and reviewed chapter data.")
    parser.add_argument("--transcript-json", type=Path, required=True)
    parser.add_argument("--translation-batch", type=Path, action="append", required=True)
    parser.add_argument("--chapters-json", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    logger = setup_logging()
    segments = load_nonempty_segments(args.transcript_json.resolve())
    batches = sorted((path.resolve() for path in args.translation_batch), key=lambda path: json.loads(path.read_text(encoding="utf-8"))["start_index"])
    translations = assemble_translations(batches, len(segments))
    chapter_data = json.loads(args.chapters_json.resolve().read_text(encoding="utf-8"))
    chapters = validate_chapters(chapter_data.get("chapters"), len(segments))
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps({"translations": translations, "chapters": chapters}, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Assembled output=%s segments=%s batches=%s chapters=%s", output, len(segments), len(batches), len(chapters))


if __name__ == "__main__":
    main()
