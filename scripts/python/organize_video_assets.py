"""Move legacy raw Whisper sidecars into each source directory's generated tree."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path


WORKSPACE = Path.cwd()
LOG_DIR = WORKSPACE / "log"
RAW_SUFFIXES = (".json", ".srt", ".md")


def setup_logging(label: str) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("organize_video_assets")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    for handler in (logging.FileHandler(LOG_DIR / f"organize_video_assets_{label}.log", encoding="utf-8"), logging.StreamHandler()):
        handler.setFormatter(formatter)
        logger.addHandler(handler)
    return logger


def main() -> None:
    parser = argparse.ArgumentParser(description="Move raw Whisper sidecars into each source directory's _generated/transcripts folder.")
    parser.add_argument("--course-dir", required=True, type=Path)
    parser.add_argument("--course-label", required=True)
    args = parser.parse_args()

    course_dir = args.course_dir.resolve()
    logger = setup_logging(args.course_label)
    videos = sorted(path for path in course_dir.rglob("*.mp4") if not path.name.endswith(".bilingual-subtitled.mp4"))
    moved = 0
    for video in videos:
        destination_dir = video.parent / "_generated" / "transcripts"
        for suffix in RAW_SUFFIXES:
            source = video.with_name(f"{video.stem}{suffix}")
            destination = destination_dir / source.name
            if not source.exists():
                continue
            if destination.exists():
                raise FileExistsError(f"refusing to overwrite existing transcript asset: {destination}")
            destination_dir.mkdir(parents=True, exist_ok=True)
            source.rename(destination)
            moved += 1
            logger.info("Moved asset=%s destination=%s", source.relative_to(WORKSPACE), destination.relative_to(WORKSPACE))
    logger.info("Finished videos=%s moved_assets=%s", len(videos), moved)


if __name__ == "__main__":
    main()
