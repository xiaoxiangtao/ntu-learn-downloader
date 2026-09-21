"""Write subtitle assets from agent-reviewed translation and chapter data.

Whisper transcription is local. This script makes no network or model call: a delegated
worker creates the reviewed learning-data JSON, and this script validates and renders it.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
from typing import Any

WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
LOGGER = logging.getLogger("build_video_learning_assets")


def setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOGGER.setLevel(logging.INFO)
    LOGGER.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / "build_video_learning_assets.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        LOGGER.addHandler(handler)


def subtitle_timestamp(seconds: float) -> str:
    milliseconds = round(seconds * 1000)
    hours, remainder = divmod(milliseconds, 3_600_000)
    minutes, remainder = divmod(remainder, 60_000)
    secs, millis = divmod(remainder, 1000)
    return f"{hours:02}:{minutes:02}:{secs:02},{millis:03}"


def note_timestamp(seconds: float) -> str:
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02}:{minutes:02}:{secs:02}"


def load_segments(transcript_path: Path) -> list[dict[str, Any]]:
    result = json.loads(transcript_path.read_text(encoding="utf-8"))
    segments = [item for item in result.get("segments", []) if item.get("text", "").strip()]
    if not segments or any("start" not in item or "end" not in item for item in segments):
        raise ValueError("Whisper JSON must contain non-empty segments with start and end timestamps")
    return segments


def load_learning_data(path: Path, segment_count: int) -> tuple[list[str], list[dict[str, Any]]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    translations, chapters = data.get("translations"), data.get("chapters")
    if not isinstance(translations, list) or len(translations) != segment_count or not all(isinstance(item, str) and item.strip() for item in translations):
        raise ValueError("learning-data translations must contain one non-empty Chinese string for every Whisper segment")
    template_prefixes = ("本段内容", "中文译文")
    if any(item.strip().startswith(template_prefixes) for item in translations):
        raise ValueError("learning-data contains template-prefixed translations instead of faithful Chinese translations")
    chinese_translations = sum(any("一" <= char <= "鿿" for char in item) for item in translations)
    if chinese_translations < max(1, int(segment_count * 0.65)):
        raise ValueError("learning-data lacks sufficient Simplified Chinese translation coverage")
    if not isinstance(chapters, list) or not chapters:
        raise ValueError("learning-data must contain at least one chapter")
    expected, required = 0, {"start_index", "end_index", "title_en", "title_zh", "summary_en", "summary_zh"}
    title_pairs: list[tuple[str, str]] = []
    for chapter in chapters:
        if not isinstance(chapter, dict) or not required.issubset(chapter):
            raise ValueError("every chapter needs ranges, bilingual titles, and bilingual summaries")
        start, end = chapter["start_index"], chapter["end_index"]
        if not isinstance(start, int) or not isinstance(end, int) or start != expected or end < start or end >= segment_count:
            raise ValueError("chapter ranges must be contiguous, ordered, and cover valid segment indexes")
        if not isinstance(chapter["title_en"], str) or not isinstance(chapter["title_zh"], str):
            raise ValueError("chapter titles must be strings")
        if sum(char.isascii() and char.isalpha() for char in chapter["title_en"]) < 3:
            raise ValueError("chapter title_en must be a meaningful English title")
        if sum("一" <= char <= "鿿" for char in chapter["title_zh"]) < 2:
            raise ValueError("chapter title_zh must be a meaningful Chinese title")
        if not isinstance(chapter["summary_en"], str) or len(chapter["summary_en"].strip()) < 40:
            raise ValueError("every chapter needs a substantive English summary")
        if not isinstance(chapter["summary_zh"], str) or sum("一" <= char <= "鿿" for char in chapter["summary_zh"]) < 20:
            raise ValueError("every chapter needs a substantive Chinese summary")
        title_pairs.append((chapter["title_en"].strip().lower(), chapter["title_zh"].strip()))
        expected = end + 1
    if expected != segment_count:
        raise ValueError("chapter ranges must cover every Whisper segment exactly once")
    if len(chapters) > 1 and len(set(title_pairs)) == 1:
        raise ValueError("all chapter titles are identical; topic segmentation is not meaningful")
    return [item.strip() for item in translations], chapters


def write_subtitles(path: Path, segments: list[dict[str, Any]], translations: list[str], bilingual: bool = False) -> None:
    lines: list[str] = []
    for index, (segment, translation) in enumerate(zip(segments, translations), start=1):
        lines.append(str(index))
        lines.append(f"{subtitle_timestamp(float(segment['start']))} --> {subtitle_timestamp(float(segment['end']))}")
        lines.extend([segment["text"].strip(), translation] if bilingual else [translation])
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def chapter_narrative(items: list[str], max_chars: int = 900, separator: str = " ") -> list[str]:
    """Merge subtitle fragments into readable paragraphs without dropping detail."""
    paragraphs, current = [], []
    size = 0
    for item in items:
        cleaned = item.strip()
        if not cleaned:
            continue
        current.append(cleaned)
        size += len(cleaned) + 1
        sentence_end = cleaned.endswith((".", "?", "!", "。", "？", "！"))
        if size >= max_chars and sentence_end:
            paragraphs.append(separator.join(current))
            current, size = [], 0
    if current:
        paragraphs.append(separator.join(current))
    return paragraphs


def write_notes(path: Path, course_label: str, video_name: str, segments: list[dict[str, Any]], translations: list[str], chapters: list[dict[str, Any]]) -> None:
    lines = [f"# {video_name}", "", f"- 课程：{course_label}", "- 来源：本地 Whisper 英文转写；课程转写编辑工作者中文翻译与主题归并。", ""]
    for chapter in chapters:
        start, end = chapter["start_index"], chapter["end_index"]
        lines.extend([
            f"## {note_timestamp(float(segments[start]['start']))}–{note_timestamp(float(segments[end]['end']))}｜{chapter['title_en']}",
            f"**中文：{chapter['title_zh']}**", "", "### Chapter overview / 本章概览",
            chapter["summary_en"].strip(), "", chapter["summary_zh"].strip(), "",
        ])
        english = chapter_narrative([segments[index]["text"] for index in range(start, end + 1)])
        chinese = chapter_narrative(translations[start:end + 1], separator="")
        lines.extend(english)
        lines.extend(["", "---", ""])
        lines.extend(chinese)
        lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")


def generated_dirs(video_path: Path) -> tuple[Path, Path, Path]:
    root = video_path.parent / "_generated"
    transcript_dir, subtitle_dir, note_dir = (root / "transcripts", root / "subtitles", root / "notes")
    for directory in (transcript_dir, subtitle_dir, note_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return transcript_dir, subtitle_dir, note_dir


def isolated_dirs(output_root: Path) -> tuple[Path, Path]:
    subtitle_dir, note_dir = output_root / "subtitles", output_root / "notes"
    for directory in (subtitle_dir, note_dir):
        directory.mkdir(parents=True, exist_ok=True)
    return subtitle_dir, note_dir


def update_manifest(manifest_path: Path, video_path: Path, assets: dict[str, Path]) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    video_rel = str(video_path.relative_to(WORKSPACE))
    for group_name in ("videos", "media_gallery"):
        for item in manifest.get(group_name, []):
            if item.get("local_path") == video_rel:
                item["learning_assets"] = {"status": "completed", **{key: str(value.relative_to(WORKSPACE)) for key, value in assets.items()}}
                manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
                LOGGER.info("Updated manifest entry group=%s video=%s", group_name, video_path.name)
                return
    raise RuntimeError(f"Video path is not present in manifest: {video_rel}")


def main() -> None:
    parser = argparse.ArgumentParser(description="Render agent-reviewed Chinese/bilingual assets from Whisper JSON.")
    parser.add_argument("--transcript-json", required=True, type=Path)
    parser.add_argument("--learning-data", required=True, type=Path, help="Agent-reviewed JSON containing translations and chapters")
    parser.add_argument("--course-label", required=True)
    parser.add_argument("--video", required=True, type=Path)
    parser.add_argument("--manifest", type=Path)
    parser.add_argument("--output-root", type=Path, help="Render into an isolated review directory without touching formal course assets")
    args = parser.parse_args()

    setup_logging()
    transcript_path, learning_path, video_path = args.transcript_json.resolve(), args.learning_data.resolve(), args.video.resolve()
    segments = load_segments(transcript_path)
    translations, chapters = load_learning_data(learning_path, len(segments))
    LOGGER.info("Render video=%s segments=%s chapters=%s", video_path.name, len(segments), len(chapters))
    if args.output_root:
        if args.manifest:
            raise ValueError("--manifest cannot be used together with isolated --output-root")
        subtitle_dir, note_dir = isolated_dirs(args.output_root.resolve())
    else:
        transcript_dir, subtitle_dir, note_dir = generated_dirs(video_path)
        expected_transcript = transcript_dir / transcript_path.name
        if transcript_path != expected_transcript:
            raise ValueError(f"transcript must be stored in {transcript_dir}: {transcript_path}")
    base = transcript_path.stem
    assets = {
        "subtitle_zh_srt": subtitle_dir / f"{base}.zh.srt",
        "subtitle_bilingual_srt": subtitle_dir / f"{base}.bilingual.srt",
        "notes_markdown": note_dir / f"{base}.notes.md",
    }
    write_subtitles(assets["subtitle_zh_srt"], segments, translations)
    write_subtitles(assets["subtitle_bilingual_srt"], segments, translations, bilingual=True)
    write_notes(assets["notes_markdown"], args.course_label, video_path.stem, segments, translations, chapters)
    if args.manifest:
        update_manifest(args.manifest.resolve(), video_path, assets)
    LOGGER.info("Finished video=%s", video_path.name)


if __name__ == "__main__":
    main()
