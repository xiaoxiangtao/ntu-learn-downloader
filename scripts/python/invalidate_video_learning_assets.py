"""Remove invalid generated learning assets while preserving source videos and raw Whisper outputs."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path


WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
DERIVATIVE_SUFFIXES = (
    ".learning.json",
    ".zh.srt",
    ".bilingual.srt",
    ".notes.md",
    ".bilingual-subtitled.mp4",
)


def setup_logging(label: str) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("invalidate_video_learning_assets")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (
        logging.FileHandler(LOG_DIR / f"invalidate_video_learning_assets_{label}.log", encoding="utf-8"),
        logging.StreamHandler(),
    ):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def assets_for_video(video: Path) -> list[Path]:
    root = video.parent / "_generated"
    name = video.stem
    return [
        root / "transcripts" / f"{name}.learning.json",
        root / "subtitles" / f"{name}.zh.srt",
        root / "subtitles" / f"{name}.bilingual.srt",
        root / "notes" / f"{name}.notes.md",
        root / "subtitled-videos" / f"{name}.bilingual-subtitled.mp4",
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description="Remove generated learning assets for every source video in a course.")
    parser.add_argument("--course-dir", required=True, type=Path)
    parser.add_argument("--course-label", required=True)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--reason", default="invalidated quality-gate failure")
    args = parser.parse_args()

    logger = setup_logging(args.course_label)
    course_dir, manifest_path = args.course_dir.resolve(), args.manifest.resolve()
    videos = sorted(path for path in course_dir.rglob("*.mp4") if not path.name.endswith(".bilingual-subtitled.mp4"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_path = {
        item.get("local_path"): item
        for group in ("videos", "media_gallery")
        for item in manifest.get(group, [])
        if item.get("local_path")
    }
    removed = 0
    for video in videos:
        for asset in assets_for_video(video):
            if asset.exists():
                asset.unlink()
                removed += 1
                logger.info("Removed asset=%s", asset.relative_to(WORKSPACE))
        item = by_path.get(str(video.relative_to(WORKSPACE)))
        if item is not None:
            item["learning_assets"] = {"status": "invalidated", "reason": args.reason}
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("Finished videos=%s removed_assets=%s", len(videos), removed)


if __name__ == "__main__":
    main()
